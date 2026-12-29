#include <cstddef>
#include <atomic>
#include <chrono>
#include <cstring>
#include <string>
#include <thread>
#include <time.h>

#include "ax_isp_3a_api.h"
#include "ax_ivps_api.h"
#include "ax_sys_api.h"
#include "ax_venc_api.h"
#include "ax_vin_api.h"
#include "dlfcn.h"
#include "sys/socket.h"

namespace {

enum Fault {
    none, low_vin, mismatch_vin, low_upstream, invalid_link, set_failed, stale_readback,
    queue_exhausted, invalid_geometry, short_block, map_failed, invalidate_failed, unmap_failed,
    release_failed, factory_dual, secondary_set_failed, secondary_stale, first_enable_failed,
    misplaced_block_start, misplaced_chroma, externally_linked, empty_output_link_table, group_crop_enabled,
    preview_ok, preview_set_failed, preview_enable_failed, preview_changes_primary, preview_is_linked,
    jpeg_create_failed, jpeg_bad_frame,
};

constexpr AX_U64 physical = 0x100000;
constexpr AX_U32 block_id = 123;
constexpr int group = 1;
constexpr int channel = 0;
constexpr int filter = 0;
constexpr int jpeg_fd = 7;

Fault fault;
AX_ISP_IQ_AE_PARAM_T ae{};
AX_IVPS_CHN_ATTR_T settings{};
AX_IVPS_PIPELINE_ATTR_T pipeline_state{};
AX_IVPS_PIPELINE_ATTR_T initial_pipeline{};
int requests;
int frame_gets;
int releases;
int maps;
int invalidates;
int unmaps;
int sets;
int invalid_calls;
int old_frames;
int pipeline_sets;
int disables;
int enables;
bool channel_enabled;
bool preview_enabled;
int preview_enables;
int preview_disables;
int preview_failure_line;
std::atomic<char> jpeg_failure;
std::atomic<int> jpeg_frame_releases;
std::atomic<int> jpeg_channel_destroys;
bool preview_primary_ready;
bool active;
bool mapped;
AX_U32 y_stride;
AX_U32 vu_stride;
AX_U32 luma_bytes;
AX_U32 block_bytes;
int plane_padding;
long long now_ns;
std::string reply;
std::string pixels;

bool expect(bool valid)
{
    invalid_calls += !valid;
    return valid;
}

bool test_preview()
{
    return fault >= preview_ok && fault <= jpeg_bad_frame;
}

bool test_jpeg_failure()
{
    return fault == jpeg_create_failed || fault == jpeg_bad_frame;
}

bool dual_pipeline()
{
    return (fault >= factory_dual && fault <= first_enable_failed) ||
        fault == externally_linked || fault == empty_output_link_table || test_preview();
}

AX_U32 plane_gap()
{
    return plane_padding;
}

int fixture_clock_gettime(int, timespec *stamp)
{
    stamp->tv_sec = now_ns / 1'000'000'000;
    stamp->tv_nsec = now_ns % 1'000'000'000;
    return 0;
}

}  // namespace

std::ptrdiff_t send(int fd, const void *data, std::size_t size, int)
{
    if (fd == jpeg_fd) {
        const auto packet = static_cast<const char *>(data);
        if (size == 2 && packet[0] == '!')
            jpeg_failure = packet[1];
        return size;
    }
    reply.append(static_cast<const char *>(data), size);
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
    if (!expect(pipe == 0))
        return -1;
    *params = ae;
    return 0;
}

#if defined(PINEACAM_FIXTURE_REAL_MSP)
using AeSetterParam = AX_ISP_IQ_AE_PARAM_T;
#else
using AeSetterParam = const AX_ISP_IQ_AE_PARAM_T;
#endif

AX_S32 AX_ISP_IQ_SetAeParam(AX_U8 pipe, AeSetterParam *params)
{
    if (!expect(pipe == 0 && params->nEnable == 1))
        return -1;
    ae = *params;
    return 0;
}

AX_S32 AX_VIN_GetPipeAttr(AX_U8 pipe, AX_VIN_PIPE_ATTR_T *attr)
{
    if (!expect(pipe == 0))
        return -1;
    attr->tPipeImgRgn.nWidth = fault == low_vin ? 320 : 2560;
    attr->tPipeImgRgn.nHeight = fault == low_vin ? 240 : 1440;
    return 0;
}

AX_S32 AX_VIN_GetChnAttr(AX_U8 pipe, AX_VIN_CHN_ID_E input, AX_VIN_CHN_ATTR_T *attr)
{
    if (!expect(pipe == 0 && input == AX_VIN_CHN_ID_MAIN))
        return -1;
    attr->nWidth = fault == low_vin ? 320 : fault == mismatch_vin ? 1920 : 2560;
    attr->nHeight = fault == low_vin ? 240 : fault == mismatch_vin ? 1080 : 1440;
    attr->eImgFormat = AX_FORMAT_YUV420_SEMIPLANAR;
    if (dual_pipeline()) {
        attr->tCompressInfo.enCompressMode = AX_COMPRESS_MODE_LOSSY;
        attr->tCompressInfo.u32CompressLevel = 4;
    }
    return 0;
}

AX_S32 AX_SYS_GetLinkBySrc(const AX_MOD_INFO_T *source, AX_LINK_DEST_T *link)
{
    if (source->enModId == AX_ID_IVPS) {
        if (!expect(dual_pipeline() && source->s32GrpId == group &&
                    (source->s32ChnId == channel || (test_preview() && source->s32ChnId == 1))))
            return -1;
        link->u32DestNum = fault == externally_linked ||
            (fault == preview_is_linked && source->s32ChnId == 1) ? 1 : 0;
        return fault == empty_output_link_table ? static_cast<AX_S32>(AX_ERR_LINK_TABLE_EMPTY) : 0;
    }
    if (!expect(source->enModId == AX_ID_VIN && source->s32GrpId == 0 && source->s32ChnId == 0))
        return -1;
    link->u32DestNum = fault == invalid_link ? 2 : 1;
    link->astDestMod[0] = {AX_ID_IVPS, group, channel};
    return 0;
}

AX_S32 AX_IVPS_GetGrpCrop(IVPS_GRP target, AX_IVPS_CROP_INFO_T *crop)
{
    if (!expect(target == group))
        return -1;
    crop->bEnable = static_cast<decltype(crop->bEnable)>(fault == group_crop_enabled);
    crop->tCropRect = {0, 0, 320, 240};
    return 0;
}

AX_S32 AX_IVPS_GetPipelineAttr(IVPS_GRP target, AX_IVPS_PIPELINE_ATTR_T *pipeline)
{
    if (!expect(target == group))
        return -1;
    *pipeline = pipeline_state;
    return 0;
}

AX_S32 AX_IVPS_DisableChn(IVPS_GRP target, IVPS_CHN output)
{
    if (output == 1) {
        ++preview_disables;
        if (!expect(test_preview() && target == group && !active && !mapped))
            return -1;
        preview_enabled = false;
        return 0;
    }
    ++disables;
    if (!expect(dual_pipeline() && target == group && output == channel && !active && !mapped))
        return -1;
    channel_enabled = false;
    return 0;
}

AX_S32 AX_IVPS_EnableChn(IVPS_GRP target, IVPS_CHN output)
{
    if (output == 1) {
        ++preview_enables;
        if (!expect(test_preview() && target == group && channel_enabled && pipeline_state.nOutChnNum == 2)
            || fault == preview_enable_failed)
            return -1;
        preview_enabled = true;
        return 0;
    }
    ++enables;
    if (!expect(dual_pipeline() && target == group && output == channel))
        return -1;
    if (fault == first_enable_failed && enables == 1)
        return -1;
    channel_enabled = true;
    return 0;
}

AX_S32 AX_IVPS_SetPipelineAttr(IVPS_GRP target, AX_IVPS_PIPELINE_ATTR_T *pipeline)
{
    ++pipeline_sets;
    if (!expect(dual_pipeline() && target == group && !channel_enabled))
        return -1;
    const auto &a = pipeline->tFilter[1][0];
    const auto &b = pipeline->tFilter[1][1];
    if (a.nDstPicWidth == 432 && b.nDstPicWidth == 320 && b.bCrop) {
        if (!expect(b.tCropRect.nX == 56))
            return -1;
        pipeline_state = *pipeline;
        return 0;
    }
    const bool request_preview = pipeline->nOutChnNum == 2;
    if (!expect((pipeline->nOutChnNum == 1 || (test_preview() && request_preview)) &&
                pipeline->nOutFifoDepth[0] == 1 &&
                !pipeline->tFilter[0][0].bEngage && !pipeline->tFilter[0][1].bEngage &&
                a.bEngage && !a.bInplace && a.eEngine == AX_IVPS_ENGINE_VPP &&
                a.eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR &&
                b.bEngage && !b.bInplace && b.eEngine == AX_IVPS_ENGINE_TDP &&
                b.eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU))
        return -1;
    for (const auto &node : pipeline->tFilter[1]) {
        if (!expect(node.nDstPicWidth == 1920 && node.nDstPicHeight == 1080 &&
                    node.nDstPicStride == 1920 && !node.bCrop && node.tCropRect.nW == 0 &&
                    node.tCropRect.nH == 0 && node.tAspectRatio.eMode == AX_IVPS_ASPECT_RATIO_STRETCH))
            return -1;
    }
    if (request_preview) {
        const auto &left = pipeline->tFilter[2][0];
        const auto &right = pipeline->tFilter[2][1];
        if (!expect(pipeline->nOutFifoDepth[1] == 1 &&
                    left.eEngine == AX_IVPS_ENGINE_VPP && left.eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR &&
                    right.eEngine == AX_IVPS_ENGINE_TDP && right.eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU &&
                    left.tFRC.fSrcFrameRate == 30.f && left.tFRC.fDstFrameRate == 1.f &&
                    right.tFRC.fSrcFrameRate == 0.f && right.tFRC.fDstFrameRate == 0.f &&
                    a.tFRC.fSrcFrameRate == 0.f && a.tFRC.fDstFrameRate == 0.f))
            return -1;
        for (const auto &node : pipeline->tFilter[2]) {
            if (!expect(node.bEngage && !node.bCrop && !node.bInplace &&
                        node.nDstPicWidth == 640 && node.nDstPicHeight == 360 && node.nDstPicStride == 640))
                return -1;
        }
    }
    pipeline_state = *pipeline;
    if (request_preview && fault == preview_changes_primary)
        pipeline_state.tFilter[1][1].nDstPicWidth = 1280;
    if (request_preview && fault == preview_set_failed)
        return -1;
    if (fault == secondary_set_failed)
        return -1;
    if (fault == secondary_stale)
        pipeline_state.tFilter[1][1].bCrop = initial_pipeline.tFilter[1][1].bCrop;
    return 0;
}

AX_S32 AX_IVPS_GetChnAttr(IVPS_GRP target, IVPS_CHN output, IVPS_FILTER engine, AX_IVPS_CHN_ATTR_T *attr)
{
    if (!expect(target == group && output == channel &&
                (engine == filter || (dual_pipeline() && engine == 1))))
        return -1;
    *attr = settings;
    if (dual_pipeline()) {
        const auto &attrs = pipeline_state.tFilter[channel + 1][engine];
        attr->nDstPicWidth = attrs.nDstPicWidth;
        attr->nDstPicHeight = attrs.nDstPicHeight;
        attr->nDstPicStride = attrs.nDstPicStride;
        attr->eDstPicFormat = attrs.eDstPicFormat;
        attr->nOutFifoDepth = pipeline_state.nOutFifoDepth[channel];
    }
    return 0;
}

AX_S32 AX_IVPS_SetChnAttr(IVPS_GRP target, IVPS_CHN output, IVPS_FILTER engine,
                         const AX_IVPS_CHN_ATTR_T *attr)
{
    ++sets;
    if (!expect(target == group && output == channel && engine == filter))
        return -1;
    if (attr->nDstPicWidth == 320 && attr->nDstPicHeight == 240) {
        settings = *attr;
        return 0;
    }
    if (!expect(attr->nDstPicWidth == 1920 && attr->nDstPicHeight == 1080 &&
                attr->nDstPicStride == 1920 && attr->eDstPicFormat == AX_FORMAT_YUV420_SEMIPLANAR_VU &&
                attr->nOutFifoDepth == 3) || fault == set_failed)
        return -1;
    if (fault != stale_readback)
        settings = *attr;
    return 0;
}

AX_S32 AX_IVPS_GetChnFrame(IVPS_GRP target, IVPS_CHN output, AX_VIDEO_FRAME_T *frame, AX_S32 timeout)
{
    if (fault == jpeg_bad_frame && output == 1) {
        frame->u32Width = 320;
        frame->u32Height = 240;
        return target == group && timeout == 0 ? 0 : -1;
    }
    if (test_jpeg_failure() && frame_gets == 0) {
        // Let the JPEG thread emit its failure before the second primary read.
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(500);
        while (!jpeg_failure && std::chrono::steady_clock::now() < deadline)
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        if (!expect(jpeg_failure != 0))
            return -1;
    }
    if (!expect(target == group && output == channel && timeout > 0 && channel_enabled && !active && !mapped))
        return -1;
    ++frame_gets;
    active = true;
    if (old_frames > 0) {
        --old_frames;
        frame->u32Width = 320;
        frame->u32Height = 240;
        return 0;
    }
    frame->u32Width = fault == invalid_geometry ? 1280 : 1920;
    frame->u32Height = 1080;
    frame->enImgFormat = AX_FORMAT_YUV420_SEMIPLANAR_VU;
    frame->u32PicStride[0] = y_stride;
    frame->u32PicStride[1] = vu_stride;
    frame->u64PhyAddr[0] = physical;
    frame->u64PhyAddr[1] = physical + luma_bytes + plane_gap() + (fault == misplaced_chroma ? 16 : 0);
    frame->u32BlkId[0] = block_id;
    frame->u64SeqNum = 1000 + frame_gets;
    frame->u64PTS = 1'000'000 + 33'333 * frame_gets;
    frame->stCompressInfo.enCompressMode = AX_COMPRESS_MODE_NONE;
    now_ns += 29'333'333;
    return 0;
}

AX_S32 AX_IVPS_ReleaseChnFrame(IVPS_GRP target, IVPS_CHN output, AX_VIDEO_FRAME_T *)
{
    if (fault == jpeg_bad_frame && output == 1) {
        ++jpeg_frame_releases;
        return target == group ? 0 : -1;
    }
    ++releases;
    if (!expect(active && !mapped && target == group && output == channel))
        return -1;
    active = false;
    return fault == release_failed ? -1 : 0;
}

AX_S32 AX_VENC_CreateChnEx(VENC_CHN *output, const AX_VENC_CHN_ATTR_T *attr)
{
    if (fault != jpeg_bad_frame || attr->stVencAttr.enType != PT_JPEG)
        return -1;
    *output = 1;
    return 0;
}

AX_S32 AX_VENC_DestroyChn(VENC_CHN output)
{
    ++jpeg_channel_destroys;
    return output == 1 ? 0 : -1;
}

AX_S32 AX_VENC_StartRecvFrame(VENC_CHN output, const AX_VENC_RECV_PIC_PARAM_T *)
{
    return output == 1 ? 0 : -1;
}

AX_S32 AX_VENC_StopRecvFrame(VENC_CHN output)
{
    return output == 1 ? 0 : -1;
}

AX_S32 AX_VENC_SendFrame(VENC_CHN, const AX_VIDEO_FRAME_INFO_T *, AX_S32) { return -1; }
AX_S32 AX_VENC_GetStream(VENC_CHN, AX_VENC_STREAM_T *, AX_S32) { return -1; }
AX_S32 AX_VENC_ReleaseStream(VENC_CHN, const AX_VENC_STREAM_T *) { return -1; }

AX_U64 AX_POOL_Handle2BlkSize(AX_BLK block)
{
    if (!expect(block == block_id && active))
        return 0;
    return block_bytes + plane_gap() - (fault == short_block ? 1 : 0);
}

AX_U64 AX_POOL_Handle2PhysAddr(AX_BLK block)
{
    if (!expect(block == block_id && active))
        return 0;
    return fault == misplaced_block_start ? physical - 64 : physical;
}

void *AX_SYS_MmapCache(AX_U64 address, AX_U32 size)
{
    ++maps;
    if (!expect(active && !mapped && address == physical && size == block_bytes + plane_gap()) || fault == map_failed)
        return nullptr;
    mapped = true;
    return pixels.data();
}

AX_S32 AX_SYS_MinvalidateCache(AX_U64 address, void *virtual_address, AX_U32 size)
{
    ++invalidates;
    if (!expect(active && mapped && address == physical && virtual_address == pixels.data() && size == block_bytes + plane_gap()))
        return -1;
    return fault == invalidate_failed ? -1 : 0;
}

AX_S32 AX_SYS_Munmap(void *virtual_address, AX_U32 size)
{
    ++unmaps;
    if (!expect(active && mapped && virtual_address == pixels.data() && size == block_bytes + plane_gap()))
        return -1;
    mapped = false;
    return fault == unmap_failed ? -1 : 0;
}

void *dlopen(const char *, int flags)
{
    return flags == (RTLD_NOLOAD | RTLD_NOW) ? &ae : nullptr;
}

void *dlsym(void *handle, const char *name)
{
    if (handle != &ae)
        return nullptr;
#define FIXTURE_SYMBOL(symbol) if (std::strcmp(name, #symbol) == 0) return reinterpret_cast<void *>(&symbol)
    FIXTURE_SYMBOL(AX_ISP_IQ_GetAeParam);
    FIXTURE_SYMBOL(AX_ISP_IQ_SetAeParam);
    FIXTURE_SYMBOL(AX_VIN_GetPipeAttr);
    FIXTURE_SYMBOL(AX_VIN_GetChnAttr);
    FIXTURE_SYMBOL(AX_SYS_GetLinkBySrc);
    FIXTURE_SYMBOL(AX_IVPS_GetGrpCrop);
    FIXTURE_SYMBOL(AX_IVPS_GetPipelineAttr);
    FIXTURE_SYMBOL(AX_IVPS_SetPipelineAttr);
    FIXTURE_SYMBOL(AX_IVPS_DisableChn);
    FIXTURE_SYMBOL(AX_IVPS_EnableChn);
    FIXTURE_SYMBOL(AX_IVPS_GetChnAttr);
    FIXTURE_SYMBOL(AX_IVPS_SetChnAttr);
    FIXTURE_SYMBOL(AX_IVPS_GetChnFrame);
    FIXTURE_SYMBOL(AX_IVPS_ReleaseChnFrame);
    FIXTURE_SYMBOL(AX_VENC_CreateChnEx);
    FIXTURE_SYMBOL(AX_VENC_DestroyChn);
    FIXTURE_SYMBOL(AX_VENC_StartRecvFrame);
    FIXTURE_SYMBOL(AX_VENC_StopRecvFrame);
    FIXTURE_SYMBOL(AX_VENC_SendFrame);
    FIXTURE_SYMBOL(AX_VENC_GetStream);
    FIXTURE_SYMBOL(AX_VENC_ReleaseStream);
    FIXTURE_SYMBOL(AX_POOL_Handle2BlkSize);
    FIXTURE_SYMBOL(AX_POOL_Handle2PhysAddr);
    FIXTURE_SYMBOL(AX_SYS_MmapCache);
    FIXTURE_SYMBOL(AX_SYS_MinvalidateCache);
    FIXTURE_SYMBOL(AX_SYS_Munmap);
#undef FIXTURE_SYMBOL
    return nullptr;
}

int dlclose(void *)
{
    return 0;
}

#ifndef CLOCK_MONOTONIC
#define CLOCK_MONOTONIC 1
#endif

#define clock_gettime fixture_clock_gettime
#include "maix_avc.cpp"
#undef clock_gettime

extern "C" void fixture_reset(int failure, int request_count, int queued_frames, int tight_planes)
{
    fault = static_cast<Fault>(failure);
    requests = request_count;
    frame_gets = releases = maps = invalidates = unmaps = sets = invalid_calls = 0;
    active = mapped = false;
    pipeline_sets = disables = enables = 0;
    preview_enables = preview_disables = preview_failure_line = 0;
    preview_enabled = preview_primary_ready = false;
    jpeg_failure = 0;
    jpeg_frame_releases = 0;
    jpeg_channel_destroys = 0;
    channel_enabled = true;
    now_ns = 100'000'000'000;
    old_frames = fault == queue_exhausted ? 5 : queued_frames;
    y_stride = tight_planes ? 1920 : 1984;
    vu_stride = tight_planes ? 1920 : 2048;
    luma_bytes = y_stride * 1080;
    block_bytes = luma_bytes + vu_stride * 540;
    plane_padding = !tight_planes && dual_pipeline() ? 64 : 0;
    reply.clear();
    ae = {};
    ae.nEnable = 1;
    ae.tAeAlgAuto.tSlowShutterParam.nFrameRateMode = 1;
    settings = {};
    settings.nDstPicWidth = 320;
    settings.nDstPicHeight = 240;
    settings.nDstPicStride = 320;
    settings.eDstPicFormat = AX_FORMAT_YUV420_SEMIPLANAR_VU;
    settings.nOutFifoDepth = 3;
    pipeline_state = {};
    pipeline_state.nOutChnNum = 1;
    pipeline_state.eFRCMode = AX_IVPS_FRC_RATIO;
    pipeline_state.nOutFifoDepth[0] = dual_pipeline() ? 1 : 3;
    auto &main_filter = pipeline_state.tFilter[1][0];
    main_filter.bEngage = static_cast<decltype(main_filter.bEngage)>(1);
    main_filter.eEngine = dual_pipeline() ? AX_IVPS_ENGINE_VPP : AX_IVPS_ENGINE_TDP;
    main_filter.nDstPicWidth = main_filter.nDstPicStride = dual_pipeline() ? 432 : 320;
    main_filter.nDstPicHeight = 240;
    main_filter.eDstPicFormat = dual_pipeline() ? AX_FORMAT_YUV420_SEMIPLANAR : AX_FORMAT_YUV420_SEMIPLANAR_VU;
    if (dual_pipeline()) {
        auto &final_filter = pipeline_state.tFilter[1][1];
        final_filter.bEngage = static_cast<decltype(final_filter.bEngage)>(1);
        final_filter.eEngine = AX_IVPS_ENGINE_TDP;
        final_filter.nDstPicWidth = final_filter.nDstPicStride = 320;
        final_filter.nDstPicHeight = 240;
        final_filter.eDstPicFormat = AX_FORMAT_YUV420_SEMIPLANAR_VU;
        final_filter.bCrop = static_cast<decltype(final_filter.bCrop)>(1);
        final_filter.tCropRect = {56, 0, 320, 240};
        final_filter.tAspectRatio.eMode = AX_IVPS_ASPECT_RATIO_AUTO;
    }
    if (fault == low_upstream) {
        auto &upstream = pipeline_state.tFilter[0][0];
        upstream.bEngage = static_cast<decltype(upstream.bEngage)>(1);
        upstream.nDstPicWidth = 320;
        upstream.nDstPicHeight = 240;
    }
    initial_pipeline = pipeline_state;
    pixels.assign(block_bytes + plane_gap(), '\2');
    for (int row = 0; row < 1080; ++row)
        std::memset(pixels.data() + row * y_stride, 10 + row % 80, 1920);
    for (int row = 0; row < 540; ++row)
        std::memset(pixels.data() + luma_bytes + plane_gap() + row * vu_stride, 150 + row % 80, 1920);
}

extern "C" void fixture_advance_encode()
{
    now_ns += 4'000'000;
}

extern "C" int fixture_counter(int index)
{
    const int counters[] = {
        frame_gets, releases, maps, invalidates, unmaps, sets, invalid_calls, active, mapped,
        pipeline_sets, disables, enables, channel_enabled,
        static_cast<int>(pipeline_state.tFilter[1][1].nDstPicWidth),
        preview_enables, preview_disables, preview_enabled, preview_failure_line, preview_primary_ready,
        static_cast<int>(pipeline_state.nOutChnNum),
    };
    return counters[index];
}

extern "C" int fixture_jpeg_counter(int index)
{
    const int counters[] = {jpeg_failure, jpeg_frame_releases, jpeg_channel_destroys};
    return counters[index];
}

extern "C" const char *fixture_reply_data()
{
    return reply.data();
}

extern "C" std::size_t fixture_reply_size()
{
    return reply.size();
}

extern "C" int fixture_preview()
{
    pineacam::video::IvpsCapture capture;
    if (!capture.find_source()) {
        PyErr_Clear();
        return -1;
    }
    if (const auto primary_failure = capture.configure(channel, 320, 240)) {
        PyErr_Clear();
        return primary_failure;
    }
    const auto preview = capture.configure_preview(640, 360);
    preview_failure_line = preview.failure_line;
    preview_primary_ready = preview.primary_ready;
    PyErr_Clear();
    if (!preview.primary_ready)
        return 2;
    std::string main_frame(capture.byte_count, '\0');
    pineacam::video::IvpsFrameTiming timing;
    const auto read_failure = capture.read_frame(main_frame.data(), timing, monotonic);
    PyErr_Clear();
    if (read_failure || static_cast<unsigned char>(main_frame[capture.width * capture.height]) != 150)
        return 3;
    return 0;
}
