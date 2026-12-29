#pragma once

#if defined(__linux__)
#include_next <sys/socket.h>
#else
#include <cstddef>

#define MSG_NOSIGNAL 0
#define MSG_DONTWAIT 0

struct iovec;
struct msghdr {
    iovec *msg_iov;
    std::size_t msg_iovlen;
};

std::ptrdiff_t send(int fd, const void *data, std::size_t size, int flags);
std::ptrdiff_t recv(int fd, void *data, std::size_t size, int flags);

inline std::ptrdiff_t sendmsg(int, const msghdr *, int)
{
    return -1;
}
#endif
