#include <array>
#include <cstdint>
#include <cstring>
#include <new>

#include <speex/speex_echo.h>

#ifdef _WIN32
#define ECHO_EXPORT extern "C" __declspec(dllexport)
#else
#define ECHO_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {
constexpr int sample_rate = 48000;
constexpr int frame_samples = sample_rate / 50;
constexpr int tail_frames = 8;
constexpr int decimation = 6;
constexpr int features_per_frame = frame_samples / decimation;
constexpr int lag_features = tail_frames * features_per_frame;

using Frame = std::array<spx_int16_t, frame_samples>;
using Features = std::array<std::int16_t, features_per_frame>;
using History = std::array<std::int16_t, lag_features + features_per_frame>;

void read_pcm(const std::uint8_t* pcm, Frame& frame) {
    for (int i = 0; i < frame_samples; ++i) {
        frame[i] = ((pcm[2 * i] | (pcm[2 * i + 1] << 8)) ^ 0x8000) - 0x8000;
    }
}

void write_pcm(const Frame& frame, std::uint8_t* pcm) {
    for (int i = 0; i < frame_samples; ++i) {
        const auto bits = static_cast<std::uint16_t>(frame[i]);
        pcm[2 * i] = static_cast<std::uint8_t>(bits);
        pcm[2 * i + 1] = static_cast<std::uint8_t>(bits >> 8);
    }
}

struct FeatureFilter {
    // Compare adjacent 12-sample averages to reduce DC and aliasing in
    // the 8 kHz correlation signal. Carry the three sums across frames.
    std::array<int, 3> previous{};

    void run(const Frame& samples, std::int16_t* features) {
        for (int i = 0; i < features_per_frame; ++i) {
            int sum = 0;
            for (int j = 0; j < decimation; ++j) {
                sum += samples[i * decimation + j];
            }
            // The scale bounds a full-frame dot product to signed 32 bits.
            features[i] = (sum + previous[0] - previous[1] - previous[2]) / 256;
            previous = {sum, previous[0], previous[1]};
        }
    }
};

// Detect a delayed, strongly correlated residual even before the adaptive
// filter has converged. Each candidate spans the same 20 ms as the mic.
bool matches(const Features& signal, const std::int16_t* reference, int signal_power,
             int reference_power, double coherence) {
    if (reference_power <= features_per_frame) {
        return false;
    }
    int dot = 0;
    for (int i = 0; i < features_per_frame; ++i) {
        dot += signal[i] * reference[i];
    }
    // Independent near speech lowers the coherence with the speaker.
    return static_cast<double>(dot) * dot > coherence * signal_power * reference_power;
}

bool echoes_reference(const Features& signal, const History& reference, double coherence,
                      int& last_match) {
    int signal_power = 0;
    int reference_power = 0;
    int last_match_power = 0;
    for (int i = 0; i < features_per_frame; ++i) {
        signal_power += signal[i] * signal[i];
        const int current = reference[lag_features + i];
        reference_power += current * current;
        const int previous = reference[last_match + i];
        last_match_power += previous * previous;
    }
    if (signal_power == 0) {
        return false;
    }
    // The direct path is usually stationary. Reuse its delay before scanning.
    if (matches(signal, reference.data() + last_match, signal_power,
                last_match_power, coherence)) {
        return true;
    }
    for (int start = lag_features; start >= 0; --start) {
        if (matches(signal, reference.data() + start, signal_power,
                    reference_power, coherence)) {
            last_match = start;
            return true;
        }
        if (start > 0) {
            const int first = reference[start - 1];
            const int last = reference[start + features_per_frame - 1];
            reference_power += first * first - last * last;
        }
    }
    return false;
}

struct Echo {
    SpeexEchoState* state = nullptr;
    History reference_history{};
    FeatureFilter reference_filter;
    FeatureFilter mic_filter;
    FeatureFilter residual_filter;
    int tail = 0;
    int mic_match = lag_features;
    int residual_match = lag_features;

    ~Echo() {
        if (state) {
            speex_echo_state_destroy(state);
        }
    }

    bool process(const std::uint8_t* mic_pcm, const std::uint8_t* reference_pcm,
                 std::uint8_t* result_pcm) {
        Frame mic, reference, residual;
        read_pcm(mic_pcm, mic);
        read_pcm(reference_pcm, reference);

        bool playing = false;
        for (const auto sample : reference) {
            playing |= sample != 0;
        }
        tail = playing ? tail_frames + 1 : (tail > 0 ? tail - 1 : 0);
        speex_echo_cancellation(state, mic.data(), reference.data(), residual.data());
        std::memmove(reference_history.data(),
                     reference_history.data() + features_per_frame,
                     lag_features * sizeof(reference_history[0]));
        reference_filter.run(reference, reference_history.data() + lag_features);
        Features features;
        residual_filter.run(residual, features.data());
        Features mic_features;
        mic_filter.run(mic, mic_features.data());

        if (tail == 0) {
            std::memcpy(result_pcm, mic_pcm, frame_samples * 2);
            return true;
        }

        std::int64_t residual_sum = 0, residual_squares = 0;
        std::int64_t removed_sum = 0, removed_squares = 0;
        for (int i = 0; i < frame_samples; ++i) {
            const std::int64_t sample = residual[i];
            const std::int64_t removed = mic[i] - sample;
            residual_sum += sample;
            residual_squares += sample * sample;
            removed_sum += removed;
            removed_squares += removed * removed;
        }
        const auto residual_power = residual_squares * frame_samples -
                                    residual_sum * residual_sum;
        const auto removed_power = removed_squares * frame_samples -
                                   removed_sum * removed_sum;
        // Endpoint already requires 45 PCM units RMS. Keep the noise floor
        // just above large, mostly-cancelled echoes (5% of removed RMS).
        constexpr std::int64_t vad_floor = std::int64_t{45 * frame_samples} *
                                          (45 * frame_samples);
        const bool loud = residual_power > vad_floor && residual_power * 400 > removed_power;
        // The adaptive filter can change the shape of an echo enough to
        // obscure its residual coherence. Also test strong raw mic matches.
        const bool eligible = loud &&
            !echoes_reference(mic_features, reference_history, 0.75, mic_match) &&
            !echoes_reference(features, reference_history, 0.50, residual_match);
        if (!eligible) {
            for (auto& sample : residual) {
                sample /= 8;
            }
        }
        write_pcm(residual, result_pcm);
        return eligible;
    }
};
}  // namespace

ECHO_EXPORT void* echo_create() {
    auto* echo = new (std::nothrow) Echo;
    if (!echo) {
        return nullptr;
    }
    echo->state = speex_echo_state_init(frame_samples, frame_samples * tail_frames);
    int rate = sample_rate;
    if (!echo->state || speex_echo_ctl(echo->state, SPEEX_ECHO_SET_SAMPLING_RATE, &rate)) {
        delete echo;
        return nullptr;
    }
    return echo;
}

ECHO_EXPORT int echo_process(void* echo, const std::uint8_t* mic,
                             const std::uint8_t* reference, std::uint8_t* out) {
    return static_cast<Echo*>(echo)->process(mic, reference, out);
}

ECHO_EXPORT void echo_destroy(void* echo) {
    delete static_cast<Echo*>(echo);
}
