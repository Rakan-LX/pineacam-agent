#include <chrono>
#include <cstring>
#include <string>
#include <thread>
#include <time.h>

#include "ax_isp_3a_api.h"
#include "dlfcn.h"
#include "sys/socket.h"

namespace {

constexpr int unrelated_setting = 893;
enum Fault {
    none, get_failed, set_failed, write_ignored, set_missing, library_missing, ae_changed, readback_failed,
};

AX_ISP_IQ_AE_PARAM_T ae{};
Fault fault;
int read_calls;
int write_calls;
int requests;
long long now_ns;
std::string response;

int fixture_clock_gettime(int, timespec *stamp)
{
    stamp->tv_sec = now_ns / 1'000'000'000;
    stamp->tv_nsec = now_ns % 1'000'000'000;
    return 0;
}

}  // namespace

std::ptrdiff_t send(int, const void *data, std::size_t size, int)
{
    response.append(static_cast<const char *>(data), size);
    return size;
}

std::ptrdiff_t recv(int, void *data, std::size_t size, int)
{
    if (requests == 0 || size == 0)
        return 0;
    --requests;
    *static_cast<char *>(data) = 'N';
    return 1;
}

AX_S32 AX_ISP_IQ_GetAeParam(AX_U8 pipe, AX_ISP_IQ_AE_PARAM_T *params)
{
    ++read_calls;
    if (pipe != 0 || fault == get_failed || (fault == readback_failed && write_calls > 0))
        return -1;
    *params = ae;
    return 0;
}

AX_S32 AX_ISP_IQ_SetAeParam(AX_U8 pipe, const AX_ISP_IQ_AE_PARAM_T *params)
{
    ++write_calls;
    if (pipe != 0 || fault == set_failed || params->nEnable != ae.nEnable ||
        params->unchanged != unrelated_setting)
        return -1;
    if (fault != write_ignored)
        ae = *params;
    if (fault == ae_changed)
        ae.nEnable = !ae.nEnable;
    return 0;
}

void *dlopen(const char *, int flags)
{
    return fault != library_missing && flags == (RTLD_NOLOAD | RTLD_NOW) ? &ae : nullptr;
}

void *dlsym(void *handle, const char *symbol)
{
    if (handle != &ae)
        return nullptr;
    if (std::strcmp(symbol, "AX_ISP_IQ_GetAeParam") == 0)
        return reinterpret_cast<void *>(&AX_ISP_IQ_GetAeParam);
    if (fault != set_missing && std::strcmp(symbol, "AX_ISP_IQ_SetAeParam") == 0)
        return reinterpret_cast<void *>(&AX_ISP_IQ_SetAeParam);
    return nullptr;
}

int dlclose(void *)
{
    return 0;
}

#ifndef CLOCK_MONOTONIC
#define CLOCK_MONOTONIC 1
#endif

// Keep production frame counting and timestamps while controlling the arrival clock.
#define clock_gettime fixture_clock_gettime
#include "maix_avc.cpp"
#undef clock_gettime

extern "C" void fixture_reset(int frame_mode, int failure, int request_count)
{
    ae = {1, {{static_cast<AX_U8>(frame_mode)}}, unrelated_setting};
    fault = static_cast<Fault>(failure);
    read_calls = 0;
    write_calls = 0;
    now_ns = 100'000'000'000;
    requests = request_count;
    response.clear();
}

extern "C" void fixture_advance(long long ns)
{
    now_ns += ns;
}

extern "C" void fixture_enable_slow_shutter()
{
    ae.tAeAlgAuto.tSlowShutterParam.nFrameRateMode = 1;
}

extern "C" int fixture_gets()
{
    return read_calls;
}

extern "C" int fixture_sets()
{
    return write_calls;
}

extern "C" const char *fixture_reply_data()
{
    return response.data();
}

extern "C" std::size_t fixture_reply_size()
{
    return response.size();
}
