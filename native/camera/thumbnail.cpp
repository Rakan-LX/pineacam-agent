// Match the existing 320x180 RGB -> grayscale -> 64x36 bicubic thumbnail.
// Both passes round to 8 bits, including the clipped border kernels.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <cstdint>

namespace {
using Byte = std::uint8_t;
constexpr int scale = 5;
constexpr int width = 64, height = 36;
constexpr int radius = 2 * scale;
constexpr int unit = 1 << 22;

struct Filter {
    int start, count;
    std::array<int, 2 * radius - 1> weights{};
};

double cubic(double x) {
    if (x < 1) return (1.5 * x - 2.5) * x * x + 1;
    return -.5 * (((x - 5) * x + 8) * x - 4);
}

template<int N>
std::array<Filter, N> filters() {
    std::array<Filter, N> result{};
    for (int i = 0; i < N; ++i) {
        auto& f = result[i];
        const int center = i * scale + scale / 2;
        f.start = std::max(0, center - radius + 1);
        f.count = std::min(N * scale, center + radius) - f.start;
        double sum = 0;
        for (int j = 0; j < f.count; ++j)
            sum += cubic(std::abs(f.start + j - center) / double(scale));
        for (int j = 0; j < f.count; ++j) {
            double value = cubic(std::abs(f.start + j - center) / double(scale));
            f.weights[j] = int(std::round(value * unit / sum));
        }
    }
    return result;
}

Byte pixel(int value) {
    return static_cast<Byte>(std::clamp((value + unit / 2) / unit, 0, 255));
}
}  // namespace

extern "C" int door_thumb_sad_v1(const Byte* a, const Byte* b, std::size_t size) noexcept {
    if (!a || !b || size != width * height) return -1;
    int sum = 0;
    for (std::size_t i = 0; i < size; ++i)
        sum += std::abs(static_cast<int>(a[i]) - b[i]);
    return sum;
}

extern "C" int door_thumb_v1(const Byte* src, std::size_t size,
                             Byte* dest, std::size_t capacity) noexcept {
    if (!src || !dest || size != width * height * scale * scale * 3 ||
        capacity < width * height) return 0;
    static const auto horizontal = filters<width>();
    static const auto vertical = filters<height>();
    Byte tmp[height * scale][width];
    for (int y = 0; y < height * scale; ++y) {
        Byte gray[width * scale];
        for (int i = 0; i < width * scale; ++i, src += 3) {
            gray[i] = (19595 * src[0] + 38470 * src[1] + 7471 * src[2] + 32768) >> 16;
        }
        for (int x = 0; x < width; ++x) {
            const auto& f = horizontal[x];
            int sum = 0;
            for (int k = 0; k < f.count; ++k)
                sum += gray[f.start + k] * f.weights[k];
            tmp[y][x] = pixel(sum);
        }
    }
    for (const auto& f : vertical) {
        int row[width]{};
        for (int k = 0; k < f.count; ++k)
            for (int x = 0; x < width; ++x)
                row[x] += tmp[f.start + k][x] * f.weights[k];
        for (int sum : row) *dest++ = pixel(sum);
    }
    return 1;
}
