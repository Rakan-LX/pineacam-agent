// Convert the panel's fixed 640x360 NV21 stream to RGB. The input and output
// belong to the caller. Never retain their pointers or allocate a full RGB copy.
#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#if defined(__aarch64__)
#include <arm_neon.h>
#endif

namespace {
using Byte = std::uint8_t;
constexpr int width = 640, height = 360;
constexpr std::size_t input_bytes = width * height * 3 / 2;
constexpr int weight = 1 << 11;

// BT.601 limited-range NV21, with the same fixed-point rounding and saturation
// as the original COLOR_YUV2RGB_NV21 conversion before bilinear interpolation.
void rgb_row(const Byte* pixels, int y, Byte* output) noexcept {
    const auto* luma = pixels + y * width;
    const auto* vu = pixels + width * height + (y / 2) * width;
#if defined(__aarch64__)
    const auto widen = [](uint8x8_t x, std::uint8_t zero) {
        return vreinterpretq_s16_u16(vsubl_u8(x, vdup_n_u8(zero)));
    };
    const auto scale = [](int16x4_t x) {
        return vmulq_n_s32(vmovl_s16(x), 1220542);
    };
    for (int x = 0; x < width; x += 8) {
        const auto chroma = widen(vld1_u8(vu + x), 128);
        const auto low = vget_low_s16(chroma), high = vget_high_s16(chroma);
        const auto v = vmovl_s16(vuzp1_s16(low, high));
        const auto u = vmovl_s16(vuzp2_s16(low, high));
        const auto light = vmaxq_s16(widen(vld1_u8(luma + x), 16), vdupq_n_s16(0));
        const auto first = scale(vget_low_s16(light)), last = scale(vget_high_s16(light));
        // Duplicate each chroma pair for two pixels, then round and saturate to bytes.
        const auto channel = [&](int32x4_t bias) {
            const auto a = vrshrq_n_s32(vaddq_s32(first, vzip1q_s32(bias, bias)), 20);
            const auto b = vrshrq_n_s32(vaddq_s32(last, vzip2q_s32(bias, bias)), 20);
            return vqmovun_s16(vcombine_s16(vmovn_s32(a), vmovn_s32(b)));
        };
        const auto red = channel(vmulq_n_s32(v, 1673527));
        const auto green = channel(vmlsq_n_s32(vmulq_n_s32(u, -409993), v, 852492));
        const auto blue = channel(vmulq_n_s32(u, 2116026));
        vst3_u8(output + 3 * x, uint8x8x3_t{{red, green, blue}});
    }
#else
    for (int x = 0; x < width; x += 2) {
        const int v = vu[x] - 128, u = vu[x + 1] - 128;
        const int r = (1 << 19) + 1673527 * v;
        const int g = (1 << 19) - 409993 * u - 852492 * v;
        const int b = (1 << 19) + 2116026 * u;
        for (int i = x; i < x + 2; ++i) {
            const int light = std::max(0, luma[i] - 16) * 1220542;
            output[3 * i]     = std::clamp((light + r) >> 20, 0, 255);
            output[3 * i + 1] = std::clamp((light + g) >> 20, 0, 255);
            output[3 * i + 2] = std::clamp((light + b) >> 20, 0, 255);
        }
    }
#endif
}

struct Tap {
    int index;
    int fraction;
};

Tap tap(int i, double scale, int limit) noexcept {
    const float at = static_cast<float>((i + .5) * scale - .5);
    const int index = std::min(static_cast<int>(at), limit - 2);
    return {index, static_cast<int>(std::nearbyint((at - index) * weight))};
}

class Horizontal {
public:
    explicit Horizontal(int w) : count(w) {
        for (int x = 0; x < w; ++x)
            taps[x] = tap(x, static_cast<double>(width) / w, width);
#if defined(__aarch64__)
        vectorized = prepare();
#endif
    }

    void apply(const Byte* row, std::uint16_t* dest) const noexcept {
#if defined(__aarch64__)
        if (vectorized) {
            for (int i = 0; i < count * 3 / 8; ++i) {
                const auto& block = blocks[i];
                const auto source = vld1q_u8(row + block.start);
                const auto a = vqtbl1_u8(source, block.index);
                const auto b = vqtbl1_u8(source, vadd_u8(block.index, vdup_n_u8(3)));
                // In Q7, (b-a) * (fraction << 4) >> 15 implements the same
                // floor as the 11-bit scalar interpolation with four bits removed.
                const auto left = vreinterpretq_s16_u16(vshll_n_u8(a, 7));
                const auto right = vreinterpretq_s16_u16(vshll_n_u8(b, 7));
                const auto delta = vqdmulhq_s16(vsubq_s16(right, left), block.fraction);
                vst1q_u16(dest + 8 * i, vreinterpretq_u16_s16(vaddq_s16(left, delta)));
            }
            return;
        }
#endif
        for (int x = 0; x < count; ++x) {
            const auto [index, fraction] = taps[x];
            const Byte* a = row + index * 3;
            for (int channel = 0; channel < 3; ++channel) {
                const int sum = a[channel] * weight + (a[channel + 3] - a[channel]) * fraction;
                dest[3 * x + channel] = static_cast<std::uint16_t>(sum >> 4);
            }
        }
    }

private:
    int count;
    Tap taps[width];
#if defined(__aarch64__)
    // For each eight output channels, gather both samples from one 16-byte
    // window when possible. Irregular or very small sizes use the scalar path.
    struct Block {
        int16x8_t fraction;
        uint8x8_t index;
        int start;
    };
    Block blocks[width * 3 / 8];
    bool vectorized;

    bool prepare() noexcept {
        if (count % 8)
            return false;
        for (int i = 0; i < count * 3; i += 8) {
            auto& block = blocks[i / 8];
            block.start = std::min(taps[i / 3].index * 3 + i % 3, 3 * width - 16);
            Byte index[8];
            std::int16_t fraction[8];
            for (int j = 0; j < 8; ++j) {
                const auto& t = taps[(i + j) / 3];
                const int relative = t.index * 3 + (i + j) % 3 - block.start;
                if (relative < 0 || relative > 12 || t.fraction >= weight)
                    return false;
                index[j] = static_cast<Byte>(relative);
                fraction[j] = static_cast<std::int16_t>(t.fraction << 4);
            }
            block.index = vld1_u8(index);
            block.fraction = vld1q_s16(fraction);
        }
        return true;
    }
#endif
};

void vertical(const std::uint16_t* a, const std::uint16_t* b, int fraction,
              Byte* dest, int count) noexcept {
    // Match the staged 8-bit INTER_LINEAR rounding, including halfway pixels.
    for (int i = 0; i < count; ++i) {
        const int first = (a[i] * (weight - fraction)) >> 16;
        const int second = (b[i] * fraction) >> 16;
        dest[i] = static_cast<Byte>((first + second + 2) >> 2);
    }
}
}  // namespace

extern "C" __attribute__((visibility("default")))
int door_panel_rgb_v1(const Byte* pixels, std::size_t size, int w, int h,
                      Byte* output, std::size_t capacity) noexcept {
    if (!pixels || size != input_bytes || !output || w <= 0 || h <= 0 ||
        w > width || h > height || capacity < static_cast<std::size_t>(w * h * 3))
        return 0;
    if (w == width && h == height) {
        for (int y = 0; y < height; ++y)
            rgb_row(pixels, y, output + y * width * 3);
        return 1;
    }

    const Horizontal horizontal(w);
    Byte rgb[3 * width];
    std::uint16_t rows[2][3 * width];
    int last = -1;
    for (int y = 0; y < h; ++y) {
        const auto [index, fraction] = tap(y, static_cast<double>(height) / h, height);
        for (int source = std::max(last + 1, index); source <= index + 1; ++source) {
            rgb_row(pixels, source, rgb);
            horizontal.apply(rgb, rows[source % 2]);
            last = source;
        }
        vertical(rows[index % 2], rows[(index + 1) % 2], fraction, output + y * w * 3, w * 3);
    }
    return 1;
}
