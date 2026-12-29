#pragma once

#include <sys/socket.h>

#if defined(PINEACAM_USE_AX_ISP) && __has_include(<ax_ivps_api.h>) && __has_include(<ax_venc_api.h>)
#define PINEACAM_JPEG_SUBSTREAM 1
#include "isp_lock.hpp"
#include <ax_ivps_api.h>
#include <ax_venc_api.h>
#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <sys/uio.h>
#include <thread>
#include <time.h>
#endif

namespace pineacam::video {

inline void jpeg_unavailable(int fd, char code)
{
#ifdef MSG_DONTWAIT
    if (fd >= 0) {
        const char message[] = {'!', code};
        ::send(fd, message, sizeof(message), MSG_DONTWAIT | MSG_NOSIGNAL);
    }
#else
    (void)fd;
    (void)code;
#endif
}

#ifdef PINEACAM_JPEG_SUBSTREAM

struct JpegApi {
    decltype(&AX_IVPS_GetChnFrame) read = nullptr;
    decltype(&AX_IVPS_ReleaseChnFrame) release_frame = nullptr;
    decltype(&AX_VENC_CreateChnEx) create = nullptr;
    decltype(&AX_VENC_DestroyChn) destroy = nullptr;
    decltype(&AX_VENC_StartRecvFrame) start = nullptr;
    decltype(&AX_VENC_StopRecvFrame) stop = nullptr;
    decltype(&AX_VENC_SendFrame) encode = nullptr;
    decltype(&AX_VENC_GetStream) stream = nullptr;
    decltype(&AX_VENC_ReleaseStream) release_stream = nullptr;

    bool load(const isp::LoadedMaix &sdk)
    {
        read = sdk.symbol<decltype(read)>("AX_IVPS_GetChnFrame");
        release_frame = sdk.symbol<decltype(release_frame)>("AX_IVPS_ReleaseChnFrame");
        create = sdk.symbol<decltype(create)>("AX_VENC_CreateChnEx");
        destroy = sdk.symbol<decltype(destroy)>("AX_VENC_DestroyChn");
        start = sdk.symbol<decltype(start)>("AX_VENC_StartRecvFrame");
        stop = sdk.symbol<decltype(stop)>("AX_VENC_StopRecvFrame");
        encode = sdk.symbol<decltype(encode)>("AX_VENC_SendFrame");
        stream = sdk.symbol<decltype(stream)>("AX_VENC_GetStream");
        release_stream = sdk.symbol<decltype(release_stream)>("AX_VENC_ReleaseStream");
        if (read && release_frame && create && destroy && start && stop &&
            encode && stream && release_stream)
            return true;
        PyErr_Clear();
        return false;
    }
};

// Each optional substream owns one JPEG channel and one IVPS frame at a time.
// The main encoder and its buffers never enter this thread.
class JpegSubstream {
public:
    JpegSubstream() = default;
    JpegSubstream(const JpegSubstream &) = delete;
    JpegSubstream &operator=(const JpegSubstream &) = delete;

    ~JpegSubstream()
    {
        stopping_ = true;
        if (thread_.joinable())
            thread_.join();
    }

    bool start(const isp::LoadedMaix &sdk, int fd, IVPS_GRP group,
               IVPS_CHN channel, int width, int height)
    {
        if (fd < 0)
            return false;
        if (thread_.joinable()) {
            jpeg_unavailable(fd, 'C');
            return false;
        }
        if ((width != 640 || height != 360) || !api_.load(sdk)) {
            jpeg_unavailable(fd, 'U');
            return false;
        }
        fd_ = fd;
        group_ = group;
        input_ = channel;
        width_ = width;
        height_ = height;
        try {
            thread_ = std::thread(&JpegSubstream::run, this);
        } catch (...) {
            jpeg_unavailable(fd_, 'C');
            return false;
        }
        return true;
    }

    bool failed() const noexcept
    {
        return failed_.load();
    }

private:
    using Clock = std::chrono::steady_clock;
    using Milliseconds = std::chrono::milliseconds;
    static constexpr std::uint32_t max_bytes = 128 * 1024;

    bool open_codec()
    {
        AX_VENC_CHN_ATTR_T attributes{};
        auto &jpeg = attributes.stVencAttr;
        jpeg.enType = PT_JPEG;
        jpeg.u32MaxPicWidth = jpeg.u32PicWidthSrc = width_;
        jpeg.u32MaxPicHeight = jpeg.u32PicHeightSrc = height_;
        jpeg.enLinkMode = AX_UNLINK_MODE;
        jpeg.enMemSource = AX_MEMORY_SOURCE_CMM;
        jpeg.u8InFifoDepth = jpeg.u8OutFifoDepth = 1;
        jpeg.s32StopWaitTime = 0;
        if (api_.create(&encoder_, &attributes) != AX_SUCCESS)
            return false;
        AX_VENC_RECV_PIC_PARAM_T receive{};
        receive.s32RecvPicNum = -1;
        if (api_.start(encoder_, &receive) == AX_SUCCESS)
            return true;
        api_.destroy(encoder_);
        encoder_ = -1;
        return false;
    }

    void close_codec()
    {
        if (encoder_ >= 0) {
            api_.stop(encoder_);
            api_.destroy(encoder_);
            encoder_ = -1;
        }
    }

    static void store(std::uint8_t *target, std::uint64_t value, int length)
    {
        for (int index = length - 1; index >= 0; --index) {
            target[index] = static_cast<std::uint8_t>(value);
            value >>= 8;
        }
    }

    bool publish(const AX_VENC_PACK_T &packet, std::uint64_t at)
    {
        const auto jpeg = packet.pu8Addr;
        const auto size = packet.u32Len;
        if (size > max_bytes)
            return true;
        if (!jpeg || size < 4 || jpeg[0] != 0xff ||
            jpeg[1] != 0xd8 || jpeg[size - 2] != 0xff || jpeg[size - 1] != 0xd9)
            return false;
        std::array<std::uint8_t, 21> header{};
        header[0] = 'J';
        store(header.data() + 1, at, 8);
        store(header.data() + 9, ++number_, 8);
        store(header.data() + 17, width_, 2);
        store(header.data() + 19, height_, 2);
        iovec buffers[] = {{header.data(), header.size()}, {jpeg, size}};
        msghdr message{};
        message.msg_iov = buffers;
        message.msg_iovlen = 2;
        // A full socket queue drops this JPEG atomically.
        ::sendmsg(fd_, &message, MSG_DONTWAIT | MSG_NOSIGNAL);
        return true;
    }

    char encode(const AX_VIDEO_FRAME_T &frame, std::uint64_t at)
    {
        AX_VIDEO_FRAME_INFO_T input{};
        input.stVFrame = frame;
        input.enModId = AX_ID_IVPS;
        if (api_.encode(encoder_, &input, 0) != AX_SUCCESS)
            return 'E';
        const auto deadline = Clock::now() + Milliseconds(250);
        while (!stopping_ && Clock::now() < deadline) {
            AX_VENC_STREAM_T result{};
            if (api_.stream(encoder_, &result, 0) == AX_SUCCESS) {
                const auto valid_stream = publish(result.stPack, at);
                if (api_.release_stream(encoder_, &result) != AX_SUCCESS)
                    return 'G';
                return valid_stream ? '\0' : 'D';
            }
            std::this_thread::sleep_for(Milliseconds(5));
        }
        return 'G';
    }

    bool valid(const AX_VIDEO_FRAME_T &frame) const
    {
        return frame.u32Width == width_ && frame.u32Height == height_ &&
               frame.u32PicStride[0] >= width_ &&
               frame.stCompressInfo.enCompressMode == AX_COMPRESS_MODE_NONE &&
               (frame.enImgFormat == AX_FORMAT_YUV420_SEMIPLANAR ||
                frame.enImgFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU);
    }

    char capture()
    {
        constexpr auto period = std::chrono::seconds(1);
        constexpr auto tolerance = Milliseconds(100);
        auto last = Clock::now();
        auto next = last;
        while (!stopping_) {
            AX_VIDEO_FRAME_T frame{};
            const auto now = Clock::now();
            if (api_.read(group_, input_, &frame, 0) != AX_SUCCESS) {
                if (now - last >= std::chrono::seconds(4))
                    return 'I';
                std::this_thread::sleep_for(Milliseconds(10));
                continue;
            }
            last = now;
            char failure = '\0';
            if (now + tolerance >= next) {
                // Keep a fixed schedule. IVPS already uses 30→1 FRC, so a
                // frame a few milliseconds early still fits the current slot.
                next += period * ((now + tolerance - next) / period + 1);
                timespec stamp{};
                if (!valid(frame)) {
                    failure = 'F';
                } else if (clock_gettime(CLOCK_MONOTONIC, &stamp) != 0) {
                    failure = 'I';
                } else {
                    failure = encode(frame, std::uint64_t(stamp.tv_sec) * 1000000000 +
                                           std::uint64_t(stamp.tv_nsec));
                }
                if (failure) {
                    // Finish tearing down an input still owned by the encoder
                    // before returning the underlying block to IVPS.
                    close_codec();
                }
            }
            if (api_.release_frame(group_, input_, &frame) != AX_SUCCESS)
                return 'I';
            if (failure)
                return failure;
        }
        return '\0';
    }

    void run()
    {
        if (!open_codec()) {
            report_failure('C');
            return;
        }
        const auto failure = capture();
        close_codec();
        if (failure && !stopping_)
            report_failure(failure);
    }

    void report_failure(char code)
    {
        // The owner may now disable and release the IVPS output.
        failed_ = true;
        jpeg_unavailable(fd_, code);
    }

    JpegApi api_;
    std::atomic<bool> stopping_{false};
    std::atomic<bool> failed_{false};
    std::thread thread_;
    int fd_ = -1;
    IVPS_GRP group_ = 0;
    IVPS_CHN input_ = 0;
    VENC_CHN encoder_ = -1;
    AX_U32 width_ = 0;
    AX_U32 height_ = 0;
    std::uint64_t number_ = 0;
};

#else

class JpegSubstream {
public:
    template <typename SDK>
    bool start(const SDK &, int fd, int, int, int, int)
    {
        jpeg_unavailable(fd, 'U');
        return false;
    }

    bool failed() const noexcept
    {
        return false;
    }
};

#endif

}  // namespace pineacam::video
