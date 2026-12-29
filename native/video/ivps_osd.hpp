#pragma once

#if !defined(PINEACAM_USE_AX_IVPS_CAPTURE)
#error IVPS OSD requires the native MaixCAM2 capture path
#endif

#include "ivps_capture.hpp"
#include "osd_tiles.hpp"

#include <ctime>

namespace pineacam::video {

// Only CHN0's second (TDP) filter. Attaching to a group filter would also
// stamp the model's JPEGs. The IvpsCapture instance must outlive this owner.
class IvpsOsd {
public:
    IvpsOsd() = default;
    IvpsOsd(const IvpsOsd &) = delete;
    IvpsOsd &operator=(const IvpsOsd &) = delete;

    ~IvpsOsd()
    {
        if (attached_)
            detach_(handle_, group, filter);
        if (handle_ != AX_IVPS_INVALID_REGION_HANDLE)
            destroy_(handle_);
        if (memory_)
            free_(physical_, memory_);
    }

    int start(IvpsCapture &capture)
    {
        const auto &sdk = capture.sdk();
        const auto get = sdk.symbol<decltype(&AX_IVPS_GetPipelineAttr)>("AX_IVPS_GetPipelineAttr");
        const auto create = sdk.symbol<decltype(&AX_IVPS_RGN_Create)>("AX_IVPS_RGN_Create");
        const auto attach = sdk.symbol<decltype(&AX_IVPS_RGN_AttachToFilter)>("AX_IVPS_RGN_AttachToFilter");
        const auto allocate = sdk.symbol<decltype(&AX_SYS_MemAlloc)>("AX_SYS_MemAlloc");
        update_ = sdk.symbol<decltype(&AX_IVPS_RGN_Update)>("AX_IVPS_RGN_Update");
        detach_ = sdk.symbol<decltype(&AX_IVPS_RGN_DetachFromFilter)>("AX_IVPS_RGN_DetachFromFilter");
        destroy_ = sdk.symbol<decltype(&AX_IVPS_RGN_Destroy)>("AX_IVPS_RGN_Destroy");
        free_ = sdk.symbol<decltype(&AX_SYS_MemFree)>("AX_SYS_MemFree");
        if (!get || !create || !attach || !allocate || !update_ || !detach_ || !destroy_ || !free_)
            return __LINE__;
        AX_IVPS_PIPELINE_ATTR_T pipeline{};
        if (capture.group() != group || capture.channel() != 0 ||
            !isp::check_status(get(group, &pipeline), "Reading the primary IVPS OSD path"))
            return __LINE__;
        const auto &output = pipeline.tFilter[1][1];
        if (pipeline.nOutChnNum < 1 || !output.bEngage || output.bInplace ||
            output.eEngine != AX_IVPS_ENGINE_TDP || output.nDstPicWidth != IvpsCapture::width ||
            output.nDstPicHeight != IvpsCapture::height ||
            output.eDstPicFormat != AX_FORMAT_YUV420_SEMIPLANAR_VU)
            return __LINE__;

        constexpr auto bytes = 2 * osd::pixels * sizeof(std::uint16_t);
        if (!isp::check_status(allocate(&physical_, &memory_, bytes, 512, nullptr),
                                "Allocating IVPS clock bitmaps") || !memory_)
            return __LINE__;
        handle_ = create();
        if (handle_ == AX_IVPS_INVALID_REGION_HANDLE)
            return __LINE__;
        if (!isp::check_status(attach(handle_, group, filter), "Attaching primary IVPS OSD"))
            return __LINE__;
        attached_ = true;
        return refresh();
    }

    int observe(double captured_at)
    {
        rate_.observe(captured_at);
        return refresh();
    }

private:
    static constexpr IVPS_GRP group = 0;
    // AX IVPS encodes channel + 1 in the high nibble, filter index in the low one.
    static constexpr IVPS_FILTER filter = 0x11;
    IVPS_RGN_HANDLE handle_ = AX_IVPS_INVALID_REGION_HANDLE;
    bool attached_ = false;
    AX_U64 physical_ = 0;
    void *memory_ = nullptr;
    decltype(&AX_IVPS_RGN_Update) update_ = nullptr;
    decltype(&AX_IVPS_RGN_DetachFromFilter) detach_ = nullptr;
    decltype(&AX_IVPS_RGN_Destroy) destroy_ = nullptr;
    decltype(&AX_SYS_MemFree) free_ = nullptr;
    osd::CaptureRate rate_;
    std::time_t shown_ = -1;
    int bank_ = 0;

    void tile(AX_IVPS_RGN_DISP_T &item, int offset, int width, int x, std::string_view label)
    {
        auto *pixels = static_cast<std::uint16_t *>(memory_) + bank_ * osd::pixels + offset;
        osd::paint(pixels, width, label);
        item.bShow = AX_TRUE;
        item.eType = AX_IVPS_RGN_TYPE_OSD;
        auto &bmp = item.uDisp.tOSD;
        bmp.u16Alpha = 255;
        bmp.enRgbFormat = AX_FORMAT_ARGB1555;
        bmp.u32BmpWidth = width;
        bmp.u32BmpHeight = osd::height;
        bmp.u32DstXoffset = x;
        bmp.u32DstYoffset = osd::margin;
        bmp.u64PhyAddr = physical_ + (bank_ * osd::pixels + offset) * sizeof(*pixels);
        bmp.pBitmap = reinterpret_cast<AX_U8 *>(pixels);
    }

    int refresh()
    {
        const auto now = std::time(nullptr);
        if (now == shown_)
            return 0;
        std::tm local{};
        char timestamp[20]{};
        if (!localtime_r(&now, &local) ||
            std::strftime(timestamp, sizeof(timestamp), "%Y-%m-%d %H:%M:%S", &local) != 19)
            return __LINE__;
        AX_IVPS_RGN_DISP_GROUP_T display{};
        display.nNum = 2;
        display.tChnAttr.nZindex = 0;
        display.tChnAttr.nAlpha = 240;
        display.tChnAttr.eFormat = AX_FORMAT_ARGB1555;
        display.tChnAttr.bSingleCanvas = AX_FALSE;
        tile(display.arrDisp[0], 0, osd::clock_width, osd::margin, timestamp);
        const auto rate = rate_.label();
        tile(display.arrDisp[1], osd::clock_width * osd::height, osd::rate_width,
             IvpsCapture::width - osd::margin - osd::rate_width, rate.data());
        if (!isp::check_status(update_(handle_, &display), "Updating primary IVPS OSD"))
            return __LINE__;
        shown_ = now;
        bank_ ^= 1;
        return 0;
    }
};

}  // namespace pineacam::video
