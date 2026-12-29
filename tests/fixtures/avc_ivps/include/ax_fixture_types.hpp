#pragma once

#include <cstdint>

// Deliberately minimal test layouts. Never include these when building for the board.
#include "ax_isp_3a_api.h"

using AX_U32 = std::uint32_t;
using AX_U64 = std::uint64_t;
using AX_BLK = AX_U32;
using IVPS_GRP = AX_S32;
using IVPS_CHN = AX_S32;
using IVPS_FILTER = AX_S32;

constexpr int AX_IVPS_MAX_GRP_NUM = 4;
constexpr int AX_IVPS_MAX_OUTCHN_NUM = 2;
constexpr int AX_IVPS_MAX_FILTER_NUM_PER_OUTCHN = 2;
enum { AX_FORMAT_YUV420_SEMIPLANAR = 3, AX_FORMAT_YUV420_SEMIPLANAR_VU = 4 };
enum { AX_COMPRESS_MODE_NONE, AX_COMPRESS_MODE_LOSSLESS, AX_COMPRESS_MODE_LOSSY };
enum { AX_IVPS_ENGINE_SCL, AX_IVPS_ENGINE_TDP, AX_IVPS_ENGINE_GDC, AX_IVPS_ENGINE_VPP };
enum { AX_IVPS_ASPECT_RATIO_STRETCH, AX_IVPS_ASPECT_RATIO_AUTO };
enum { AX_IVPS_FRC_RATIO };
enum { AX_ID_VIN = 5, AX_ID_IVPS = 6 };
constexpr bool AX_FALSE = false;
constexpr AX_S32 AX_ERR_LINK_UNEXIST = -101;
constexpr AX_S32 AX_ERR_LINK_TABLE_EMPTY = -102;
enum AX_VIN_CHN_ID_E { AX_VIN_CHN_ID_MAIN };

struct VinRegion {
    AX_U32 nWidth;
    AX_U32 nHeight;
};
struct AX_VIN_PIPE_ATTR_T {
    VinRegion tPipeImgRgn;
};
struct IvpsCompression {
    int enCompressMode;
    AX_U32 u32CompressLevel;
};
struct AX_VIN_CHN_ATTR_T {
    AX_U32 nWidth;
    AX_U32 nHeight;
    int eImgFormat;
    IvpsCompression tCompressInfo;
};
struct AX_MOD_INFO_T {
    int enModId;
    AX_S32 s32GrpId;
    AX_S32 s32ChnId;
};
struct AX_LINK_DEST_T {
    AX_U32 u32DestNum;
    AX_MOD_INFO_T astDestMod[2];
};
struct IvpsCrop {
    int nX;
    int nY;
    AX_U32 nW;
    AX_U32 nH;
};
struct AX_IVPS_CROP_INFO_T {
    bool bEnable;
    IvpsCrop tCropRect;
};
struct IvpsRatio {
    int eMode;
    IvpsCrop tRect;
};
struct IvpsRateControl {
    float fSrcFrameRate;
    float fDstFrameRate;
};
struct IvpsFilter {
    bool bEngage;
    int eEngine;
    bool bCrop;
    bool bInplace;
    IvpsCrop tCropRect;
    AX_U32 nDstPicWidth;
    AX_U32 nDstPicHeight;
    AX_U32 nDstPicStride;
    int eDstPicFormat;
    IvpsCompression tCompressInfo;
    IvpsRatio tAspectRatio;
    IvpsRateControl tFRC;
};
struct AX_IVPS_PIPELINE_ATTR_T {
    AX_U32 nOutChnNum;
    AX_U32 nOutFifoDepth[AX_IVPS_MAX_OUTCHN_NUM];
    IvpsFilter tFilter[AX_IVPS_MAX_OUTCHN_NUM + 1][AX_IVPS_MAX_FILTER_NUM_PER_OUTCHN];
    int eFRCMode;
};
struct AX_IVPS_CHN_ATTR_T {
    AX_U32 nDstPicWidth;
    AX_U32 nDstPicHeight;
    AX_U32 nDstPicStride;
    int eDstPicFormat;
    AX_U32 nOutFifoDepth;
};
struct AX_VIDEO_FRAME_T {
    AX_U32 u32Width;
    AX_U32 u32Height;
    int enImgFormat;
    AX_U32 u32PicStride[2];
    AX_U64 u64PhyAddr[2];
    AX_U32 u32BlkId[2];
    AX_U64 u64SeqNum;
    AX_U64 u64PTS;
    IvpsCompression stCompressInfo;
};

AX_S32 AX_VIN_GetPipeAttr(AX_U8, AX_VIN_PIPE_ATTR_T *);
AX_S32 AX_VIN_GetChnAttr(AX_U8, AX_VIN_CHN_ID_E, AX_VIN_CHN_ATTR_T *);
AX_S32 AX_SYS_GetLinkBySrc(const AX_MOD_INFO_T *, AX_LINK_DEST_T *);
AX_S32 AX_IVPS_GetGrpCrop(IVPS_GRP, AX_IVPS_CROP_INFO_T *);
AX_S32 AX_IVPS_GetPipelineAttr(IVPS_GRP, AX_IVPS_PIPELINE_ATTR_T *);
AX_S32 AX_IVPS_SetPipelineAttr(IVPS_GRP, AX_IVPS_PIPELINE_ATTR_T *);
AX_S32 AX_IVPS_DisableChn(IVPS_GRP, IVPS_CHN);
AX_S32 AX_IVPS_EnableChn(IVPS_GRP, IVPS_CHN);
AX_S32 AX_IVPS_GetChnAttr(IVPS_GRP, IVPS_CHN, IVPS_FILTER, AX_IVPS_CHN_ATTR_T *);
AX_S32 AX_IVPS_SetChnAttr(IVPS_GRP, IVPS_CHN, IVPS_FILTER, const AX_IVPS_CHN_ATTR_T *);
AX_S32 AX_IVPS_GetChnFrame(IVPS_GRP, IVPS_CHN, AX_VIDEO_FRAME_T *, AX_S32);
AX_S32 AX_IVPS_ReleaseChnFrame(IVPS_GRP, IVPS_CHN, AX_VIDEO_FRAME_T *);
AX_U64 AX_POOL_Handle2BlkSize(AX_BLK);
AX_U64 AX_POOL_Handle2PhysAddr(AX_BLK);
void *AX_SYS_MmapCache(AX_U64, AX_U32);
AX_S32 AX_SYS_MinvalidateCache(AX_U64, void *, AX_U32);
AX_S32 AX_SYS_Munmap(void *, AX_U32);
