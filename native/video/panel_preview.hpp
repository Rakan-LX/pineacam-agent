#pragma once

#include <array>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

namespace pineacam::video {

// Shared main-stream NV21, reduced to the LCD's native width. One atomic local
// packet per frame. A stalled or closed panel must never backpressure VENC.
class PanelPreview {
public:
    PanelPreview() = default;
    PanelPreview(const PanelPreview &) = delete;
    PanelPreview &operator=(const PanelPreview &) = delete;
    ~PanelPreview() { disconnect(); }

    void offer(const char *source, double captured_at)
    {
        if (fd_ < 0) {
            if (captured_at < retry_at_)
                return;
            retry_at_ = captured_at + 1.0;
            if (!connect_panel())
                return;
        }

        const auto *input = reinterpret_cast<const std::uint8_t *>(source);
        // Box-filter 3x3 luma. Chroma uses the central VU pair in each 3x3 block.
        for (int y = 0; y < height; ++y) {
            const auto *row = input + y * 3 * stride;
            for (int x = 0; x < width; ++x) {
                const auto *p = row + x * 3;
                pixels_[y * width + x] = (sum3(p) + sum3(p + stride) + sum3(p + 2 * stride) + 4) / 9;
            }
        }
        const auto *chroma = input + stride * height * 3;
        for (int y = 0; y < height / 2; ++y) {
            const auto *row = chroma + (y * 3 + 1) * stride;
            auto *dst = pixels_.data() + (height + y) * width;
            for (int x = 0; x < width; x += 2) {
                dst[x] = row[3 * x + 2];
                dst[x + 1] = row[3 * x + 3];
            }
        }
        iovec buffers[] = {{&captured_at, sizeof(captured_at)}, {pixels_.data(), pixels_.size()}};
        msghdr msg{};
        msg.msg_iov = buffers;
        msg.msg_iovlen = 2;
        if (::sendmsg(fd_, &msg, MSG_DONTWAIT | MSG_NOSIGNAL) < 0 &&
            errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)
            disconnect();
    }

private:
    static constexpr int width = 640;
    static constexpr int height = 360;
    static constexpr int stride = width * 3;
    std::array<std::uint8_t, width * height * 3 / 2> pixels_;
    int fd_ = -1;
    double retry_at_ = 0;

    static unsigned sum3(const std::uint8_t *p) { return p[0] + p[1] + p[2]; }

    void disconnect()
    {
        if (fd_ >= 0)
            ::close(fd_);
        fd_ = -1;
    }

    bool connect_panel()
    {
        fd_ = ::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
        if (fd_ < 0)
            return false;
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        constexpr char path[] = "/run/pineacam-door-panel.sock";
        static_assert(sizeof(path) <= sizeof(addr.sun_path));
        std::memcpy(addr.sun_path, path, sizeof(path));
        const int bytes = 512 * 1024;
        ucred peer{};
        socklen_t size = sizeof(peer);
        if (::setsockopt(fd_, SOL_SOCKET, SO_SNDBUF, &bytes, sizeof(bytes)) == 0 &&
            ::connect(fd_, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) == 0 &&
            ::getsockopt(fd_, SOL_SOCKET, SO_PEERCRED, &peer, &size) == 0 && peer.uid == 0)
            return true;
        disconnect();
        return false;
    }
};

}  // namespace pineacam::video
