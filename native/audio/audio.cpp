#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <limits>

#ifdef _WIN32
#define AUDIO_EXPORT extern "C" __declspec(dllexport)
#else
#define AUDIO_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {
// Symmetric 61-tap low-pass FIR, center to right edge. Keep the exact binary64
// coefficients of native.audio.pcm._taps on the board. No NumPy on first use.
constexpr double taps[] = {
     0x1.287e566598962p-2,  0x1.007f77779ebf3p-2,  0x1.380b65f5651c2p-3,
     0x1.50e5f8a4a8cf7p-5, -0x1.2d17574ff69fcp-5, -0x1.e2981f0b9476dp-5,
    -0x1.2085d51bac00ep-5,  0x1.eddb1f652b168p-9,  0x1.d1e8eda49b2c7p-6,
     0x1.b921d6ebe6b0ep-6,  0x1.ef9668f45750ap-8, -0x1.82eafae19d37ap-7,
    -0x1.276939bdef745p-6, -0x1.50bcb6c220f6dp-7,  0x1.47e124ee96e3dp-9,
     0x1.4e0aac7b2c192p-7,  0x1.21b43faad2e73p-7,  0x1.db0bc82fab5e7p-10,
    -0x1.25719ca5fbc18p-8, -0x1.82a9adf0ed10ap-8, -0x1.7b838ddbc46aep-9,
     0x1.2a6b9e7e74153p-10, 0x1.98c906f25c2e7p-9,  0x1.34e77faa73a52p-9,
     0x1.241ca63e8b842p-12,-0x1.4dbc47662d447p-10,-0x1.7cc02586c8160p-10,
    -0x1.420a3d881bd10p-11, 0x1.8a8bd514c7f83p-12, 0x1.c74e04d8d6c2fp-11,
     0x1.67788836a4c71p-11,
};

static_assert(sizeof(float) == 4 && std::numeric_limits<float>::is_iec559);

float read_float(const std::uint8_t* bytes) {
    const std::uint32_t bits = bytes[0] | (bytes[1] << 8) | (bytes[2] << 16) |
                               (std::uint32_t{bytes[3]} << 24);
    float sample;
    std::memcpy(&sample, &bits, sizeof(sample));
    return sample;
}

void write_float(std::uint8_t* out, float value) {
    std::uint32_t bits;
    std::memcpy(&bits, &value, sizeof(value));
    for (int i = 0; i < 4; ++i)
        out[i] = static_cast<std::uint8_t>(bits >> (8 * i));
}

int sample_at(const std::uint8_t* pcm, std::size_t index) {
    const auto* bytes = pcm + index * 2;
    return ((bytes[0] | (bytes[1] << 8)) ^ 0x8000) - 0x8000;
}

template <typename Number>
void write_sample(std::uint8_t* out, std::size_t index, Number value) {
    if (value > 32767) {
        value = 32767;
    } else if (value < -32768) {
        value = -32768;
    }
    const auto bits = static_cast<std::uint16_t>(static_cast<int>(value));
    out[index * 2] = static_cast<std::uint8_t>(bits);
    out[index * 2 + 1] = static_cast<std::uint8_t>(bits >> 8);
}
}  // namespace

AUDIO_EXPORT void audio_extract_left(const std::uint8_t* stereo, std::size_t frames,
                                     std::uint8_t* mono) {
    for (std::size_t i = 0; i < frames; ++i) {
        mono[i * 2] = stereo[i * 8 + 2];
        mono[i * 2 + 1] = stereo[i * 8 + 3];
    }
}

// Return zero when the float32 NumPy path is required, otherwise 1 (quiet)
// or 2 (loud). Detection and endpoint state live with the Python caller.
AUDIO_EXPORT int audio_prepare_vad(const std::uint8_t* pcm, std::size_t frames,
                                   std::uint8_t* signal) {
    if (frames != 960) {
        return 0;
    }
    int sum = 0;
    int sum_absolute = 0;
    std::int64_t squares = 0;
    for (std::size_t i = 0; i < frames; ++i) {
        const int sample = sample_at(pcm, i);
        sum += sample;
        sum_absolute += std::abs(sample);
        squares += sample * sample;
    }
    // Bound any partial sum by the larger of the positive and negative
    // totals so NumPy's float32 reduction adds exactly in any order.
    if (sum_absolute + std::abs(sum) > (1 << 25)) {
        return 0;
    }
    const auto count = static_cast<std::int64_t>(frames);
    const double variance = static_cast<double>(squares * count -
        static_cast<std::int64_t>(sum) * sum) / (count * count);
    // Preserve NumPy's float32 decision immediately around its RMS threshold.
    constexpr double threshold = 45.0 * 45.0;
    if (std::abs(variance - threshold) < 0.1) {
        return 0;
    }
    const float mean = static_cast<float>(sum) / static_cast<float>(frames);
    for (std::size_t i = 0; i < frames; ++i) {
        const float centered = static_cast<float>(sample_at(pcm, i)) - mean;
        write_sample(signal, i, centered * 5.0f);
    }
    return variance > threshold ? 2 : 1;
}

AUDIO_EXPORT void audio_resample_48_to_16(const std::uint8_t* pcm, std::size_t frames,
                                          std::uint8_t* out) {
    constexpr std::size_t radius = sizeof(taps) / sizeof(taps[0]) - 1;
    for (std::size_t center = 0; center < frames; center += 3) {
        double sample = taps[0] * sample_at(pcm, center);
        if (center >= radius && frames - center > radius) {
            for (std::size_t offset = 1; offset <= radius; ++offset) {
                sample += taps[offset] * (sample_at(pcm, center - offset) +
                                          sample_at(pcm, center + offset));
            }
        } else {
            // NumPy's same-sized convolution implicitly pads both ends with zero.
            for (std::size_t offset = 1; offset <= radius; ++offset) {
                if (offset <= center) {
                    sample += taps[offset] * sample_at(pcm, center - offset);
                }
                if (offset < frames - center) {
                    sample += taps[offset] * sample_at(pcm, center + offset);
                }
            }
        }
        write_sample(out, center / 3, sample);
    }
}

AUDIO_EXPORT void audio_gain(const std::uint8_t* pcm, std::size_t frames,
                             double gain, std::uint8_t* out) {
    for (std::size_t i = 0; i < frames; ++i)
        write_sample(out, i, sample_at(pcm, i) * gain);
}

AUDIO_EXPORT void audio_pcm_to_float(const std::uint8_t* pcm, std::size_t frames,
                                     std::uint8_t* out) {
    for (std::size_t i = 0; i < frames; ++i)
        write_float(out + i * 4, sample_at(pcm, i) / 32768.0f);
}

// Model audio is float32 LE, 24 kHz. Interpolate after clipping, duplicating
// the last sample as the previous streaming protocol did at chunk boundaries.
AUDIO_EXPORT int audio_float_24_to_48(const std::uint8_t* data, std::size_t frames,
                                      std::uint8_t* out) {
    float previous = 0;
    for (std::size_t i = 0; i < frames; ++i) {
        const float sample = read_float(data + i * 4);
        if (!std::isfinite(sample))
            return 0;
        const float current = std::clamp(sample, -1.0f, 1.0f);
        if (i != 0)
            write_sample(out, i * 2 - 1, (previous + current) * 16384.0f);
        write_sample(out, i * 2, current * 32768.0f);
        previous = current;
    }
    if (frames != 0)
        write_sample(out, frames * 2 - 1, previous * 32768.0f);
    return 1;
}

// A 20 ms, 16 kHz window fits in int64 even at full scale. The gate excludes
// DC, including in the short final window. The output is normalized globally.
AUDIO_EXPORT int audio_asr_float(const std::uint8_t* pcm, std::size_t frames,
                                double gate, double min_scale, std::uint8_t* out) {
    constexpr std::size_t window = 320;
    std::int64_t sum = 0;
    int low = 32767, high = -32768;
    bool active = false;
    for (std::size_t first = 0; first < frames; first += window) {
        const std::size_t count = std::min(window, frames - first);
        std::int64_t total = 0, squares = 0;
        for (std::size_t i = first; i < first + count; ++i) {
            const int value = sample_at(pcm, i);
            total += value;
            squares += value * value;
            low = std::min(low, value);
            high = std::max(high, value);
        }
        const double threshold = gate * count;
        if (squares * static_cast<std::int64_t>(count) - total * total > threshold * threshold)
            active = true;
        sum += total;
    }
    if (!active)
        return 0;
    const double mean = static_cast<double>(sum) / frames;
    const double scale = std::max({min_scale, high - mean, mean - low});
    for (std::size_t i = 0; i < frames; ++i)
        write_float(out + i * 4, static_cast<float>((sample_at(pcm, i) - mean) / scale));
    return 1;
}

namespace {
// Removing the mean keeps a constant DC offset from triggering speech. A
// bounded 30 s PCM16 clip has exact integer sums in both accumulators.
double ac_rms(const std::uint8_t* pcm, std::size_t frames, int& peak) {
    std::int64_t sum = 0, squares = 0;
    for (std::size_t i = 0; i < frames; ++i) {
        const int sample = sample_at(pcm, i);
        sum += sample;
        squares += sample * sample;
        peak = std::max(peak, std::abs(sample));
    }
    const double mean = static_cast<double>(sum) / frames;
    const double power = static_cast<double>(squares) / frames;
    return std::sqrt(std::max(0.0, power - mean * mean));
}
}  // namespace

AUDIO_EXPORT double audio_rms(const std::uint8_t* pcm, std::size_t frames) {
    int peak = 0;
    return frames ? ac_rms(pcm, frames, peak) : 0.0;
}

// Return the retained sample count. The caller chooses the quiet tail and gain.
AUDIO_EXPORT std::size_t audio_prompt_stats(const std::uint8_t* pcm, std::size_t frames,
                                            int quiet, std::size_t trim_after,
                                            std::size_t keep, double* stats) {
    std::size_t end = frames;
    while (end && std::abs(sample_at(pcm, end - 1)) <= quiet)
        --end;
    if (!end)
        return 0;
    if (frames - end >= trim_after)
        frames = end + std::min(keep, frames - end);

    int peak = 0;
    stats[0] = ac_rms(pcm, frames, peak);
    stats[1] = peak;
    return frames;
}
