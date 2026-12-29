// No board, MSP headers or camera required.
#include "../native/video/osd_tiles.hpp"

#include <algorithm>
#include <cassert>
#include <string>

using namespace pineacam::video::osd;

int main()
{
    CaptureRate rate;
    assert(std::string(rate.label().data()) == "--.- FPS");
    for (int i = 0; i <= 30; ++i)
        rate.observe(4. + i / 30.);
    assert(std::string(rate.label().data()) == "30.0 FPS");
    for (int i = 1; i <= 30; ++i)
        rate.observe(5. + i / 15.);
    assert(std::string(rate.label().data()) == "15.0 FPS");
    rate.observe(4.);
    assert(std::string(rate.label().data()) == "--.- FPS");

    std::array<std::uint16_t, pixels + 2> buffer{};
    buffer.front() = buffer.back() = 1234;
    auto *clock = buffer.data() + 1;
    auto *fps = clock + clock_width * height;
    paint(clock, clock_width, "2026-12-26 09:08:07");
    paint(fps, rate_width, "30.0 FPS");
    assert(buffer.front() == 1234 && buffer.back() == 1234);
    assert(clock[0] == 0 && fps[0] == 0);
    assert(std::count(clock, fps, 0xffff) > 3000);
    assert(std::count(fps, fps + rate_width * height, 0xffff) > 1200);
    const auto old = buffer;
    paint(clock, clock_width, "2026-12-26 09:08:08");
    assert(old != buffer);
    assert(std::equal(fps, fps + rate_width * height, old.data() + 1 + clock_width * height));
}
