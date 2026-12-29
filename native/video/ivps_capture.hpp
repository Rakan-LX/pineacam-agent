#pragma once

#include <cstdint>

namespace pineacam::video {

struct IvpsFrameTiming {
    double read_return_at = 0;
    double copy_done_at = 0;
    std::uint64_t sequence = 0;
    std::uint64_t pts = 0;
};

}  // namespace pineacam::video

#if defined(PINEACAM_USE_AX_IVPS_CAPTURE)
#if !defined(PINEACAM_USE_AX_ISP)
#error IVPS capture requires the matching MaixCAM2 MSP and ISP support
#endif

#include "isp_lock.hpp"

#include <ax_ivps_api.h>
#include <ax_sys_api.h>
#include <ax_vin_api.h>

#include <cstddef>
#include <cstring>
#include <limits>

namespace pineacam::video {

class IvpsCapture {
public:
    static constexpr int width = 1920;
    static constexpr int height = 1080;
    static constexpr std::size_t byte_count = width * height * 3 / 2;
    static constexpr IVPS_CHN preview_channel = 1;
    struct PreviewResult {
        int failure_line;
        bool primary_ready;
    };

    ~IvpsCapture()
    {
        if (disable_preview_)
            disable_preview_(group_, preview_channel);
    }

    isp::LoadedMaix &sdk() { return sdk_; }
    IVPS_GRP group() const { return group_; }
    IVPS_CHN channel() const { return channel_; }
    bool stop_preview()
    {
        if (disable_preview_ &&
            !isp::check_status(disable_preview_(group_, preview_channel), "Disabling the IVPS preview output"))
            return false;
        disable_preview_ = nullptr;
        return true;
    }

    bool find_source()
    {
        if (!sdk_.open())
            return false;
        const auto get_pipe = sdk_.symbol<decltype(&AX_VIN_GetPipeAttr)>("AX_VIN_GetPipeAttr");
        const auto get_channel = sdk_.symbol<decltype(&AX_VIN_GetChnAttr)>("AX_VIN_GetChnAttr");
        if (!get_pipe || !get_channel)
            return false;
        AX_VIN_PIPE_ATTR_T pipe{};
        AX_VIN_CHN_ATTR_T channel{};
        if (!isp::check_status(get_pipe(isp::pipe_id, &pipe), "Reading VIN pipe attributes") ||
            !isp::check_status(get_channel(isp::pipe_id, AX_VIN_CHN_ID_MAIN, &channel),
                               "Reading VIN output attributes"))
            return false;
        source_width = channel.nWidth;
        source_height = channel.nHeight;
        return check(valid_source(source_width, source_height) &&
                     source_width == pipe.tPipeImgRgn.nWidth &&
                     source_height == pipe.tPipeImgRgn.nHeight &&
                     (channel.eImgFormat == AX_FORMAT_YUV420_SEMIPLANAR ||
                      channel.eImgFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU),
                     "VIN does not supply a native 1080p-or-larger NV12/NV21 image");
    }

    // Preserve the line inside this header for the existing redacted failure report.
    int configure(long channel, int bootstrap_width, int bootstrap_height)
    {
        const auto get_link = sdk_.symbol<decltype(&AX_SYS_GetLinkBySrc)>("AX_SYS_GetLinkBySrc");
        const auto get_pipeline = sdk_.symbol<decltype(&AX_IVPS_GetPipelineAttr)>("AX_IVPS_GetPipelineAttr");
        const auto get_crop = sdk_.symbol<decltype(&AX_IVPS_GetGrpCrop)>("AX_IVPS_GetGrpCrop");
        const auto get_channel = sdk_.symbol<decltype(&AX_IVPS_GetChnAttr)>("AX_IVPS_GetChnAttr");
        const auto set_channel = sdk_.symbol<decltype(&AX_IVPS_SetChnAttr)>("AX_IVPS_SetChnAttr");
        get_frame_ = sdk_.symbol<decltype(&AX_IVPS_GetChnFrame)>("AX_IVPS_GetChnFrame");
        release_frame_ = sdk_.symbol<decltype(&AX_IVPS_ReleaseChnFrame)>("AX_IVPS_ReleaseChnFrame");
        block_address_ = sdk_.symbol<decltype(&AX_POOL_Handle2PhysAddr)>("AX_POOL_Handle2PhysAddr");
        block_size_ = sdk_.symbol<decltype(&AX_POOL_Handle2BlkSize)>("AX_POOL_Handle2BlkSize");
        map_ = sdk_.symbol<decltype(&AX_SYS_MmapCache)>("AX_SYS_MmapCache");
        invalidate_ = sdk_.symbol<decltype(&AX_SYS_MinvalidateCache)>("AX_SYS_MinvalidateCache");
        unmap_ = sdk_.symbol<decltype(&AX_SYS_Munmap)>("AX_SYS_Munmap");
        if (!get_link || !get_pipeline || !get_crop || !get_channel || !set_channel || !get_frame_ ||
            !release_frame_ || !block_address_ || !block_size_ || !map_ || !invalidate_ || !unmap_)
            return __LINE__;

        const AX_MOD_INFO_T source{AX_ID_VIN, isp::pipe_id, AX_VIN_CHN_ID_MAIN};
        AX_LINK_DEST_T link{};
        if (!isp::check_status(get_link(&source, &link), "Reading the VIN data link"))
            return __LINE__;
        const auto &link_target = link.astDestMod[0];
        if (!check(link.u32DestNum == 1 && link_target.enModId == AX_ID_IVPS &&
                   link_target.s32GrpId >= 0 && link_target.s32GrpId < AX_IVPS_MAX_GRP_NUM &&
                   channel >= 0 && channel < AX_IVPS_MAX_OUTCHN_NUM,
                   "Expected one IVPS group linked to the camera VIN"))
            return __LINE__;
        group_ = link_target.s32GrpId;
        channel_ = static_cast<IVPS_CHN>(channel);

        AX_IVPS_PIPELINE_ATTR_T pipeline{};
        if (!isp::check_status(get_pipeline(group_, &pipeline), "Reading the camera IVPS pipeline"))
            return __LINE__;
        AX_IVPS_CROP_INFO_T group_crop{};
        if (!isp::check_status(get_crop(group_, &group_crop), "Reading the camera IVPS group crop") ||
            !check(!group_crop.bEnable, "Expected the camera IVPS group crop to be disabled"))
            return __LINE__;
        if (!check(channel_ < pipeline.nOutChnNum, "Camera channel is outside the IVPS pipeline"))
            return __LINE__;
        for (const auto &upstream : pipeline.tFilter[0]) {
            if (!upstream.bEngage)
                continue;
            if (!check((!upstream.bCrop || valid_source(upstream.tCropRect.nW, upstream.tCropRect.nH)) &&
                       (upstream.nDstPicWidth == 0 ||
                        valid_source(upstream.nDstPicWidth, upstream.nDstPicHeight)),
                       "The IVPS input path is already cropped or scaled below 1080p"))
                return __LINE__;
        }
        if (!check(pipeline.nOutFifoDepth[channel_] >= 1 && pipeline.nOutFifoDepth[channel_] <= 4,
                   "Camera output FIFO depth is outside the supported range"))
            return __LINE__;
        old_width_ = bootstrap_width;
        old_height_ = bootstrap_height;
        queued_old_frames_ = pipeline.nOutFifoDepth[channel_] + 1;
        const auto &filters = pipeline.tFilter[channel_ + 1];
        if (filters[0].bEngage && filters[1].bEngage) {
            const AX_MOD_INFO_T output{AX_ID_IVPS, group_, channel_};
            if (!check(unlinked_output(get_link, output), "Camera output must have no other linked users"))
                return __LINE__;
            return configure_pipeline(pipeline, get_pipeline, bootstrap_width, bootstrap_height);
        }
        const IVPS_FILTER filter = filters[0].bEngage ? 0 : 1;
        if (!check(filters[filter].bEngage, "Camera output filter is unavailable"))
            return __LINE__;
        const auto &output = filters[filter];
        if (!check(!output.bInplace &&
                   (!output.bCrop || valid_source(output.tCropRect.nW, output.tCropRect.nH)),
                   "The IVPS output filter does not have a native 1080p-or-larger source"))
            return __LINE__;

        AX_IVPS_CHN_ATTR_T attributes{};
        if (!isp::check_status(get_channel(group_, channel_, filter, &attributes),
                               "Reading the camera IVPS output"))
            return __LINE__;
        if (!check(attributes.nDstPicWidth == bootstrap_width &&
                   attributes.nDstPicHeight == bootstrap_height &&
                   attributes.eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU &&
                   attributes.nOutFifoDepth >= 1 && attributes.nOutFifoDepth <= 4 &&
                   output.tCompressInfo.enCompressMode == AX_COMPRESS_MODE_NONE,
                   "Unexpected IVPS output attributes for the standalone camera"))
            return __LINE__;
        attributes.nDstPicWidth = width;
        attributes.nDstPicHeight = height;
        attributes.nDstPicStride = width;
        if (!isp::check_status(set_channel(group_, channel_, filter, &attributes),
                               "Setting the camera IVPS output to 1080p NV21"))
            return __LINE__;
        if (!isp::check_status(get_channel(group_, channel_, filter, &attributes),
                               "Reading back the camera IVPS output"))
            return __LINE__;
        if (!check(attributes.nDstPicWidth == width && attributes.nDstPicHeight == height &&
                     attributes.nDstPicStride == width &&
                     attributes.eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU &&
                     attributes.nOutFifoDepth >= 1, "IVPS did not confirm its 1080p NV21 output"))
            return __LINE__;
        return 0;
    }

    int read_frame(char *destination, IvpsFrameTiming &timing, double (*now)())
    {
        for (;;) {
            Frame frame(group_, channel_, release_frame_);
            const auto status = get_frame_(group_, channel_, &frame.value, 500);
            const double read_return_at = now();
            if (!isp::check_status(status, "Reading the camera IVPS frame"))
                return __LINE__;
            frame.acquired = true;
            const auto &data = frame.value;
            if (queued_old_frames_ > 0 && data.u32Width == old_width_ && data.u32Height == old_height_) {
                --queued_old_frames_;
                if (!frame.release())
                    return __LINE__;
                continue;
            }
            queued_old_frames_ = 0;
            double copy_done_at = 0;
            const int copy_failure = copy_pixels(data, destination, copy_done_at, now);
            if (copy_failure)
                return copy_failure;
            const IvpsFrameTiming sample{read_return_at, copy_done_at, data.u64SeqNum, data.u64PTS};
            if (!frame.release())
                return __LINE__;
            timing = sample;
            return 0;
        }
    }

    PreviewResult configure_preview(int preview_width, int preview_height)
    {
        const auto get = sdk_.symbol<decltype(&AX_IVPS_GetPipelineAttr)>("AX_IVPS_GetPipelineAttr");
        const auto set = sdk_.symbol<decltype(&AX_IVPS_SetPipelineAttr)>("AX_IVPS_SetPipelineAttr");
        const auto disable = sdk_.symbol<decltype(&AX_IVPS_DisableChn)>("AX_IVPS_DisableChn");
        const auto enable = sdk_.symbol<decltype(&AX_IVPS_EnableChn)>("AX_IVPS_EnableChn");
        const auto get_link = sdk_.symbol<decltype(&AX_SYS_GetLinkBySrc)>("AX_SYS_GetLinkBySrc");
        if (!get || !set || !disable || !enable || !get_link)
            return {__LINE__, true};
        AX_IVPS_PIPELINE_ATTR_T original{};
        if (!isp::check_status(get(group_, &original), "Reading the IVPS preview channel configuration"))
            return {__LINE__, true};
        const auto &main_filters = original.tFilter[channel_ + 1];
        if (!check(channel_ == 0 && original.nOutChnNum == 1 &&
                   original.eFRCMode == AX_IVPS_FRC_RATIO &&
                   main_filters[0].bEngage && main_filters[0].eEngine == AX_IVPS_ENGINE_VPP &&
                   main_filters[1].bEngage && main_filters[1].eEngine == AX_IVPS_ENGINE_TDP &&
                   ((preview_width == 640 && preview_height == 360) ||
                    (preview_width == 1280 && preview_height == 720)),
                   "Expected one owned IVPS output and a supported preview profile"))
            return {__LINE__, true};
        const AX_MOD_INFO_T output{AX_ID_IVPS, group_, preview_channel};
        if (!check(unlinked_output(get_link, output), "The preview IVPS output has another linked user"))
            return {__LINE__, true};

        auto updated = original;
        updated.nOutChnNum = 2;
        updated.nOutFifoDepth[preview_channel] = 1;
        auto &preview_filters = updated.tFilter[preview_channel + 1];
        for (int index = 0; index < AX_IVPS_MAX_FILTER_NUM_PER_OUTCHN; ++index) {
            auto &filter = preview_filters[index];
            filter = main_filters[index];
            filter.nDstPicWidth = preview_width;
            filter.nDstPicHeight = preview_height;
            filter.nDstPicStride = preview_width;
            filter.tFRC = {};
        }
        preview_filters[0].tFRC.fSrcFrameRate = 30.0f;
        preview_filters[0].tFRC.fDstFrameRate = 1.0f;

        if (!isp::check_status(disable(group_, channel_), "Preparing the owned IVPS group for the preview output"))
            return {__LINE__, false};
        auto restore_primary = [&] {
            AX_IVPS_PIPELINE_ATTR_T restored{};
            return set(group_, &original) == 0 && enable(group_, channel_) == 0 &&
                   get(group_, &restored) == 0 && restored.nOutChnNum == 1 &&
                   outputs_match(restored, original, channel_);
        };
        if (!isp::check_status(set(group_, &updated), "Configuring the independent IVPS preview output"))
            return {__LINE__, restore_primary()};
        if (!isp::check_status(enable(group_, channel_), "Re-enabling the primary IVPS output"))
            return {__LINE__, restore_primary()};
        if (!isp::check_status(enable(group_, preview_channel), "Enabling the independent IVPS preview output")) {
            disable(group_, preview_channel);
            return {__LINE__, disable(group_, channel_) == 0 && restore_primary()};
        }
        AX_IVPS_PIPELINE_ATTR_T actual{};
        const auto &preview_actual = actual.tFilter[preview_channel + 1];
        if (!isp::check_status(get(group_, &actual), "Reading back the primary and preview IVPS outputs") ||
            !check(actual.nOutChnNum == 2 && actual.nOutFifoDepth[preview_channel] == 1 &&
                   preview_actual[0].tFRC.fSrcFrameRate == 30.0f &&
                   preview_actual[0].tFRC.fDstFrameRate == 1.0f &&
                   outputs_match(actual, updated, channel_) &&
                   outputs_match(actual, updated, preview_channel),
                   "IVPS did not confirm the independent one-frame-per-second preview output")) {
            const bool disabled = disable(group_, preview_channel) == 0;
            if (!disabled)
                disable_preview_ = disable;
            return {__LINE__, disabled && disable(group_, channel_) == 0 && restore_primary()};
        }
        disable_preview_ = disable;
        return {0, true};
    }

    AX_U32 source_width = 0;
    AX_U32 source_height = 0;

private:
    static bool unlinked_output(decltype(&AX_SYS_GetLinkBySrc) get_link, const AX_MOD_INFO_T &output)
    {
        AX_LINK_DEST_T outgoing{};
        const AX_S32 status = get_link(&output, &outgoing);
        return (status == 0 && outgoing.u32DestNum == 0) ||
               status == static_cast<AX_S32>(AX_ERR_LINK_UNEXIST) ||
               status == static_cast<AX_S32>(AX_ERR_LINK_TABLE_EMPTY);
    }

    static bool outputs_match(const AX_IVPS_PIPELINE_ATTR_T &actual,
                              const AX_IVPS_PIPELINE_ATTR_T &expected, IVPS_CHN channel)
    {
        if (actual.nOutFifoDepth[channel] != expected.nOutFifoDepth[channel])
            return false;
        for (int index = 0; index < AX_IVPS_MAX_FILTER_NUM_PER_OUTCHN; ++index) {
            const auto &read = actual.tFilter[channel + 1][index];
            const auto &requested = expected.tFilter[channel + 1][index];
            if (!read.bEngage || read.eEngine != requested.eEngine ||
                read.nDstPicWidth != requested.nDstPicWidth ||
                read.nDstPicHeight != requested.nDstPicHeight ||
                read.nDstPicStride != requested.nDstPicStride ||
                read.eDstPicFormat != requested.eDstPicFormat ||
                read.bCrop || read.bInplace ||
                read.tCompressInfo.enCompressMode != AX_COMPRESS_MODE_NONE)
                return false;
        }
        return true;
    }

    int configure_pipeline(const AX_IVPS_PIPELINE_ATTR_T &original,
                           decltype(&AX_IVPS_GetPipelineAttr) get_pipeline,
                           int bootstrap_width, int bootstrap_height)
    {
        const auto &original_filters = original.tFilter[channel_ + 1];
        if (!check(original_filters[0].eEngine == AX_IVPS_ENGINE_VPP &&
                   !original_filters[0].bInplace &&
                   original_filters[0].eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR &&
                   original_filters[0].tCompressInfo.enCompressMode == AX_COMPRESS_MODE_NONE &&
                   original_filters[1].eEngine == AX_IVPS_ENGINE_TDP &&
                   !original_filters[1].bInplace &&
                   original_filters[1].eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU &&
                   original_filters[1].tCompressInfo.enCompressMode == AX_COMPRESS_MODE_NONE &&
                   original_filters[1].nDstPicWidth == bootstrap_width &&
                   original_filters[1].nDstPicHeight == bootstrap_height,
                   "Unexpected VPP-to-TDP camera output pipeline"))
            return __LINE__;
        const auto disable = sdk_.symbol<decltype(&AX_IVPS_DisableChn)>("AX_IVPS_DisableChn");
        const auto enable = sdk_.symbol<decltype(&AX_IVPS_EnableChn)>("AX_IVPS_EnableChn");
        const auto set = sdk_.symbol<decltype(&AX_IVPS_SetPipelineAttr)>("AX_IVPS_SetPipelineAttr");
        if (!disable || !enable || !set)
            return __LINE__;

        AX_IVPS_PIPELINE_ATTR_T updated = original;
        for (auto &filter : updated.tFilter[channel_ + 1]) {
            filter.nDstPicWidth = width;
            filter.nDstPicHeight = height;
            filter.nDstPicStride = width;
            filter.bCrop = AX_FALSE;
            filter.tCropRect = {};
            filter.tAspectRatio = {};
        }
        if (!isp::check_status(disable(group_, channel_), "Disabling the owned camera IVPS output"))
            return __LINE__;

        auto restore_disabled_channel = [&] {
            auto restored = original;
            if (set(group_, &restored) == 0)
                enable(group_, channel_);
        };
        if (!isp::check_status(set(group_, &updated), "Updating the owned camera IVPS filters")) {
            restore_disabled_channel();
            return __LINE__;
        }
        if (!isp::check_status(enable(group_, channel_), "Enabling the owned camera IVPS output")) {
            restore_disabled_channel();
            return __LINE__;
        }
        AX_IVPS_PIPELINE_ATTR_T actual{};
        if (!isp::check_status(get_pipeline(group_, &actual), "Reading back both camera IVPS filters")) {
            if (disable(group_, channel_) == 0)
                restore_disabled_channel();
            return __LINE__;
        }
        for (int index = 0; index < AX_IVPS_MAX_FILTER_NUM_PER_OUTCHN; ++index) {
            const auto &filter = actual.tFilter[channel_ + 1][index];
            if (!check(actual.nOutChnNum == original.nOutChnNum &&
                       actual.nOutFifoDepth[channel_] == original.nOutFifoDepth[channel_] &&
                       filter.bEngage && !filter.bCrop && !filter.bInplace &&
                       filter.nDstPicWidth == width && filter.nDstPicHeight == height &&
                       filter.nDstPicStride == width &&
                       filter.eEngine == original_filters[index].eEngine &&
                       filter.eDstPicFormat == original_filters[index].eDstPicFormat &&
                       filter.tCompressInfo.enCompressMode == AX_COMPRESS_MODE_NONE,
                       "IVPS did not confirm an uncropped 1080p path through both filters")) {
                if (disable(group_, channel_) == 0)
                    restore_disabled_channel();
                return __LINE__;
            }
        }
        return 0;
    }

    class Frame {
    public:
        Frame(IVPS_GRP group, IVPS_CHN channel, decltype(&AX_IVPS_ReleaseChnFrame) release)
            : group_(group), channel_(channel), release_(release) {}
        Frame(const Frame &) = delete;
        Frame &operator=(const Frame &) = delete;
        ~Frame()
        {
            if (acquired)
                release_(group_, channel_, &value);
        }
        bool release()
        {
            acquired = false;
            return isp::check_status(release_(group_, channel_, &value), "Releasing the camera IVPS frame");
        }
        AX_VIDEO_FRAME_T value{};
        bool acquired = false;
    private:
        IVPS_GRP group_;
        IVPS_CHN channel_;
        decltype(&AX_IVPS_ReleaseChnFrame) release_;
    };

    class Mapping {
    public:
        Mapping(void *address, AX_U32 size, decltype(&AX_SYS_Munmap) unmap)
            : data(static_cast<const char *>(address)), size_(size), unmap_(unmap) {}
        Mapping(const Mapping &) = delete;
        Mapping &operator=(const Mapping &) = delete;
        ~Mapping()
        {
            if (data)
                unmap_(const_cast<char *>(data), size_);
        }
        bool close()
        {
            const auto status = unmap_(const_cast<char *>(data), size_);
            data = nullptr;
            return isp::check_status(status, "Unmapping the camera IVPS frame");
        }
        const char *data;
    private:
        AX_U32 size_;
        decltype(&AX_SYS_Munmap) unmap_;
    };

    static bool check(bool condition, const char *message)
    {
        if (!condition)
            PyErr_SetString(PyExc_RuntimeError, message);
        return condition;
    }

    static bool valid_source(AX_U32 w, AX_U32 h)
    {
        return w >= width && w <= 8192 && h >= height && h <= 4320;
    }

    int copy_pixels(const AX_VIDEO_FRAME_T &frame, char *destination,
                    double &copy_done_at, double (*now)()) const
    {
        const AX_U32 y_stride = frame.u32PicStride[0];
        const AX_U32 vu_stride = frame.u32PicStride[1] ? frame.u32PicStride[1] : y_stride;
        if (!check(frame.u32Width == width && frame.u32Height == height &&
                   frame.enImgFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU &&
                   frame.stCompressInfo.enCompressMode == AX_COMPRESS_MODE_NONE &&
                   y_stride >= width && y_stride <= 8192 && y_stride % 16 == 0 &&
                   vu_stride >= width && vu_stride <= 8192 && vu_stride % 16 == 0 &&
                   frame.u64PhyAddr[0], "Invalid IVPS frame dimensions, format, or stride"))
            return __LINE__;
        const AX_U32 luma_bytes = y_stride * height;
        const AX_U32 vu_bytes = vu_stride * (height / 2);
        const AX_U64 block_address = block_address_(frame.u32BlkId[0]);
        const AX_U64 block_bytes = block_size_(frame.u32BlkId[0]);
        const AX_U64 y_address = frame.u64PhyAddr[0];
        const AX_U64 vu_address = frame.u64PhyAddr[1] ? frame.u64PhyAddr[1] : y_address + luma_bytes;
        if (!check(block_address && y_address >= block_address &&
                   y_address - block_address <= block_bytes && vu_address >= y_address &&
                   vu_address - y_address >= luma_bytes,
                   "IVPS NV21 plane addresses are outside the source block"))
            return __LINE__;
        const AX_U64 available = block_bytes - (y_address - block_address);
        const AX_U64 vu_offset = vu_address - y_address;
        if (!check(vu_offset <= available && vu_bytes <= available - vu_offset &&
                   vu_offset <= std::numeric_limits<AX_U32>::max() - vu_bytes,
                   "IVPS NV21 planes do not fit in the source block"))
            return __LINE__;
        const auto mapped_bytes = static_cast<AX_U32>(vu_offset + vu_bytes);
        void *address = map_(frame.u64PhyAddr[0], mapped_bytes);
        if (!check(address && address != reinterpret_cast<void *>(-1), "Mapping the camera IVPS frame failed"))
            return __LINE__;
        Mapping mapping(address, mapped_bytes, unmap_);
        if (!isp::check_status(invalidate_(frame.u64PhyAddr[0], address, mapped_bytes),
                               "Invalidating the camera IVPS frame cache"))
            return __LINE__;
        if (y_stride == width && vu_stride == width && vu_offset == luma_bytes) {
            std::memcpy(destination, mapping.data, byte_count);
        } else {
            copy_plane(destination, mapping.data, y_stride, height);
            copy_plane(destination + width * height, mapping.data + vu_offset, vu_stride, height / 2);
        }
        copy_done_at = now();
        if (!mapping.close())
            return __LINE__;
        return 0;
    }

    static void copy_plane(char *destination, const char *source, AX_U32 stride, int rows)
    {
        if (stride == width) {
            std::memcpy(destination, source, width * rows);
            return;
        }
        for (int row = 0; row < rows; ++row)
            std::memcpy(destination + row * width, source + row * stride, width);
    }

    isp::LoadedMaix sdk_;
    IVPS_GRP group_ = -1;
    IVPS_CHN channel_ = -1;
    AX_U32 old_width_ = 0;
    AX_U32 old_height_ = 0;
    int queued_old_frames_ = 0;
    decltype(&AX_IVPS_GetChnFrame) get_frame_ = nullptr;
    decltype(&AX_IVPS_ReleaseChnFrame) release_frame_ = nullptr;
    decltype(&AX_POOL_Handle2PhysAddr) block_address_ = nullptr;
    decltype(&AX_POOL_Handle2BlkSize) block_size_ = nullptr;
    decltype(&AX_SYS_MmapCache) map_ = nullptr;
    decltype(&AX_SYS_MinvalidateCache) invalidate_ = nullptr;
    decltype(&AX_SYS_Munmap) unmap_ = nullptr;
    decltype(&AX_IVPS_DisableChn) disable_preview_ = nullptr;
};

}  // namespace pineacam::video
#endif
