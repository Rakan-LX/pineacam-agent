#include "annex_b.hpp"

#include <algorithm>
#include <cstdint>

#ifdef _WIN32
#define AVC_EXPORT extern "C" __declspec(dllexport)
#else
#define AVC_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {
// Only first_mb_in_slice and slice_type are needed. Take at most eight
// encoded bytes and remove emulation-prevention bytes inside that prefix.
bool slice_header(std::string_view nal, std::uint32_t& first, std::uint32_t& type) noexcept {
    const std::size_t size = std::min<std::size_t>(nal.size(), 8);
    std::uint64_t bits = 0;
    int remaining = 0;
    for (std::size_t i = 0; i < size; ++i) {
        if (i >= 2 && nal[i] == 3 && nal[i - 1] == 0 && nal[i - 2] == 0)
            continue;
        bits = (bits << 8) | static_cast<unsigned char>(nal[i]);
        remaining += 8;
    }
    auto read_ue = [&](std::uint32_t& result) {
        int zeros = 0;
        while (remaining > 0 && ((bits >> (remaining - 1)) & 1) == 0) {
            --remaining;
            ++zeros;
        }
        if (remaining <= zeros)
            return false;
        remaining -= zeros + 1;
        const auto mask = (std::uint64_t{1} << (zeros + 1)) - 1;
        result = static_cast<std::uint32_t>(((bits >> remaining) & mask) - 1);
        return true;
    };
    return read_ue(first) && read_ue(type);
}
}  // namespace

// No access-unit copies or allocations. Return a static diagnostic or null on
// success. The caller owns the input and five size_t outputs (IDR, SPS/PPS spans).
AVC_EXPORT const char* video_inspect_annex_b(const char* bytes, std::size_t size,
                                            std::size_t* result) noexcept {
    using pineacam::video::find_start;
    const std::string_view data(bytes, size);
    auto current = find_start(data, 0);
    if (current.marker == size || data.find_first_not_of('\0') < current.marker)
        return "expected an Annex B access unit";

    unsigned picture = 0, headers = 0;
    result[1] = result[2] = result[3] = result[4] = 0;
    while (current.marker < size) {
        const auto start = current.data;
        current = find_start(data, start);
        auto end = current.marker;
        if (end - start < 2 || (data[start] & 0x80))
            return "invalid H.264 NAL unit";
        const unsigned kind = data[start] & 31;
        if (kind == 7 || kind == 8) {
            if (picture || kind != 7 + headers)
                return "H.264 SPS and PPS must precede the picture in order";
            while (end > start && data[end - 1] == 0)
                --end;
            result[1 + 2 * headers] = start;
            result[2 + 2 * headers] = end;
            ++headers;
        } else if (kind == 1 || kind == 5) {
            std::uint32_t first, type;
            if (!slice_header(data.substr(start + 1, end - start - 1), first, type))
                return "truncated H.264 slice header";
            const bool intra = type == 2 || type == 7;
            if (!intra && (kind == 5 || (type != 0 && type != 5)))
                return "expected H.264 I/P slices without frame reordering";
            if ((first == 0) != (picture == 0) || (picture && picture != kind))
                return "expected one H.264 picture per access unit";
            picture = kind;
        } else if (kind == 6 || kind == 9) {
            if (picture)
                return "H.264 AUD and SEI must precede the picture";
        } else if (kind != 12) {
            return "unsupported H.264 NAL unit";
        }
    }
    if (!picture)
        return "H.264 access unit has no picture";
    if ((picture == 5 || headers) && headers != 2)
        return "H.264 access unit must carry both SPS and PPS";
    result[0] = picture == 5;
    return nullptr;
}
