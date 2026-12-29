#pragma once

#include <array>
#include <cstdint>
#include <string_view>

namespace pineacam::video::osd {

constexpr int margin = 24;
constexpr int height = 48;
constexpr int clock_width = 480;
constexpr int rate_width = 224;
constexpr int pixels = (clock_width + rate_width) * height;

// Measure capture cadence, including gaps. The first image has no rate yet.
class CaptureRate {
public:
    void observe(double now)
    {
        if (count_ && now <= last_) {
            count_ = 0;
            head_ = 0;
        }
        last_ = now;
        samples_[head_] = now;
        head_ = (head_ + 1) % samples_.size();
        if (count_ < samples_.size())
            ++count_;
    }

    std::array<char, 9> label() const
    {
        std::array<char, 9> result{"--.- FPS"};
        if (count_ < 2)
            return result;
        const double elapsed = last_ - samples_[count_ == samples_.size() ? head_ : 0];
        if (elapsed >= .5) {
            const double rate = (count_ - 1) / elapsed;
            // Format without depending on the worker's decimal-point locale.
            const int tenths = static_cast<int>(rate * 10 + .5);
            result[0] = tenths >= 100 ? '0' + tenths / 100 : ' ';
            result[1] = '0' + tenths / 10 % 10;
            result[3] = '0' + tenths % 10;
        }
        return result;
    }

private:
    std::array<double, 31> samples_{};
    std::size_t count_ = 0;
    std::size_t head_ = 0;
    double last_ = 0;
};

// Five-bit rows of the small fixed alphabet used by both ARGB1555 tiles.
inline const std::uint8_t *glyph(char c)
{
    static constexpr std::string_view alphabet = "0123456789-:.FPS ";
    static constexpr std::uint8_t letters[][7] = {
        {14,17,17,17,17,17,14}, {4,12,4,4,4,4,14}, {14,17,1,2,4,8,31},
        {30,1,1,14,1,1,30}, {2,6,10,18,31,2,2}, {31,16,16,30,1,1,30},
        {14,16,16,30,17,17,14}, {31,1,2,4,8,8,8}, {14,17,17,14,17,17,14},
        {14,17,17,15,1,1,14}, {0,0,0,14,0,0,0}, {0,4,4,0,4,4,0},
        {0,0,0,0,0,4,4}, {31,16,16,30,16,16,16}, {30,17,17,30,16,16,16},
        {15,16,16,14,1,1,30}, {},
    };
    const auto index = alphabet.find(c);
    return letters[index == alphabet.npos ? alphabet.size() - 1 : index];
}

inline void paint(std::uint16_t *tile, int width, std::string_view label)
{
    constexpr int scale = 4;
    constexpr int radius = 10;
    constexpr int advance = 6 * scale;
    constexpr int top = (height - 7 * scale) / 2;
    if (label.size() > static_cast<std::size_t>(width / advance))
        return;
    const int left = (width - static_cast<int>(label.size()) * advance + scale) / 2;
    for (int y = 0; y < height; ++y) {
        const int dy = y < radius ? radius - y : y >= height - radius ? y - height + 1 + radius : 0;
        for (int x = 0; x < width; ++x) {
            const int dx = x < radius ? radius - x : x >= width - radius ? x - width + 1 + radius : 0;
            tile[y * width + x] = dx * dx + dy * dy > radius * radius ? 0 : 0x8443;
        }
    }
    int x = left;
    for (const char c : label) {
        const auto *rows = glyph(c);
        for (int row = 0; row < 7; ++row) {
            for (int col = 0; col < 5; ++col) {
                if (!(rows[row] & (16 >> col)))
                    continue;
                for (int i = 0; i < scale; ++i) {
                    auto *dst = tile + (top + row * scale + i) * width + x + col * scale;
                    for (int j = 0; j < scale; ++j)
                        dst[j] = 0xffff;
                }
            }
        }
        x += advance;
    }
}

}  // namespace pineacam::video::osd
