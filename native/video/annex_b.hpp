#pragma once

#include <cstddef>
#include <string_view>

namespace pineacam::video {
struct Start {
    std::size_t marker;
    std::size_t data;
};

// Locate a three- or four-byte Annex B start code. Search for the final 01
// with the platform's byte search, then check only its immediate predecessors.
inline Start find_start(std::string_view bytes, std::size_t offset) noexcept {
    if (offset < bytes.size() && bytes.size() - offset >= 3) {
        auto pos = offset + 2;
        while ((pos = bytes.find('\1', pos)) != std::string_view::npos) {
            if (bytes[pos - 1] == 0 && bytes[pos - 2] == 0) {
                const bool four = pos - offset >= 3 && bytes[pos - 3] == 0;
                return {pos - (four ? 3 : 2), pos + 1};
            }
            ++pos;
        }
    }
    return {bytes.size(), bytes.size()};
}
}  // namespace pineacam::video
