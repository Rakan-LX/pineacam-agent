#pragma once

#if defined(__linux__)
#include_next <sys/uio.h>
#else
#include <cstddef>

struct iovec {
    void *iov_base;
    std::size_t iov_len;
};
#endif
