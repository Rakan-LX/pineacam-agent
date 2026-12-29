#pragma once

#include "ax_fixture_types.hpp"

using VENC_CHN = AX_S32;
enum { AX_SUCCESS = 0, PT_JPEG = 26, AX_UNLINK_MODE = 0, AX_MEMORY_SOURCE_CMM = 0 };

struct AX_VENC_CHN_ATTR_T {
    struct {
        int enType;
        AX_U32 u32MaxPicWidth;
        AX_U32 u32MaxPicHeight;
        AX_U32 u32PicWidthSrc;
        AX_U32 u32PicHeightSrc;
        int enLinkMode;
        int enMemSource;
        AX_U8 u8InFifoDepth;
        AX_U8 u8OutFifoDepth;
        AX_S32 s32StopWaitTime;
    } stVencAttr;
};
struct AX_VIDEO_FRAME_INFO_T {
    AX_VIDEO_FRAME_T stVFrame;
    int enModId;
};
struct AX_VENC_RECV_PIC_PARAM_T {
    AX_S32 s32RecvPicNum;
};
struct AX_VENC_PACK_T {
    AX_U8 *pu8Addr;
    AX_U32 u32Len;
};
struct AX_VENC_STREAM_T {
    AX_VENC_PACK_T stPack;
};

AX_S32 AX_VENC_CreateChnEx(VENC_CHN *, const AX_VENC_CHN_ATTR_T *);
AX_S32 AX_VENC_DestroyChn(VENC_CHN);
AX_S32 AX_VENC_StartRecvFrame(VENC_CHN, const AX_VENC_RECV_PIC_PARAM_T *);
AX_S32 AX_VENC_StopRecvFrame(VENC_CHN);
AX_S32 AX_VENC_SendFrame(VENC_CHN, const AX_VIDEO_FRAME_INFO_T *, AX_S32);
AX_S32 AX_VENC_GetStream(VENC_CHN, AX_VENC_STREAM_T *, AX_S32);
AX_S32 AX_VENC_ReleaseStream(VENC_CHN, const AX_VENC_STREAM_T *);
