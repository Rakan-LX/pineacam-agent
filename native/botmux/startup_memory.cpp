// Linux/glibc, 64-bit. BotMux 3.85.0 (Bun 1.5.0) reserves a 256 MiB
// anonymous arena during startup. The board has no swap, and a running
// camera can leave less than this much headroom for commitment accounting.
#include <atomic>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <dlfcn.h>
#include <sys/mman.h>
#include <unistd.h>

static_assert(sizeof(off_t) == 8 && sizeof(void*) == 8);

namespace {
std::atomic<bool> startup{false};

// The dedicated daemon passes the loader setting only to BotMux workers.
// Drop it before a worker starts a Python provider or another child.
__attribute__((constructor)) void initialize(int argc, char** argv, char**) {
    char executable[128]{};
    if (argc < 2 || !argv || !argv[1] || geteuid() == 0 ||
        readlink("/proc/self/exe", executable, sizeof(executable) - 1) <= 0 ||
        std::strcmp(executable, "/usr/local/bin/botmux") != 0) return;
    if (std::strcmp(argv[1], "__worker") == 0) {
        unsetenv("LD_PRELOAD");
    } else if (std::strcmp(argv[1], "__daemon") != 0) {
        return;
    }
    startup.store(true);
}

using Map = void* (*)(void*, size_t, int, int, int, off_t);

void* map(void* addr, size_t length, int prot, int flags, int fd, off_t offset) noexcept {
    static const auto original = reinterpret_cast<Map>(dlsym(RTLD_NEXT, "mmap"));
    if (!original) {
        errno = ENOSYS;
        return MAP_FAILED;
    }
    const bool first_arena = !addr && length == 256ULL * 1024 * 1024 &&
        prot == (PROT_READ | PROT_WRITE) && flags == (MAP_PRIVATE | MAP_ANONYMOUS) &&
        fd == -1 && offset == 0 && startup.exchange(false);
    const int prior = errno;
    void* result = original(addr, length, prot, flags, fd, offset);
    if (!first_arena || result != MAP_FAILED || errno != ENOMEM) return result;

    // Only retry the failed reservation. Writes still need real memory.
    errno = prior;
    return original(addr, length, prot, flags | MAP_NORESERVE, fd, offset);
}
}  // namespace

extern "C" void* mmap(void* a, size_t n, int prot, int flags, int fd, off_t offset) noexcept {
    return map(a, n, prot, flags, fd, offset);
}

extern "C" void* mmap64(void* a, size_t n, int prot, int flags, int fd, off64_t offset) noexcept {
    return map(a, n, prot, flags, fd, offset);
}
