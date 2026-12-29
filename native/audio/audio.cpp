#include <cmath>
#include <cstddef>
#include <cstdint>

#ifdef _WIN32
#define AUDIO_EXPORT extern "C" __declspec(dllexport)
#else
#define AUDIO_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {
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

AUDIO_EXPORT void audio_speech_copy(const std::uint8_t* pcm, std::size_t frames,
                                    const double* taps, std::uint8_t* out) {
    constexpr std::size_t radius = 30;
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
