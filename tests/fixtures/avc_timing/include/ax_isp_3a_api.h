#pragma once

#include <cstdint>

// Test-only layout. The target build must use the matching vendor SDK headers.
using AX_U8 = std::uint8_t;
using AX_S32 = std::int32_t;

struct AX_ISP_IQ_AE_PARAM_T {
    AX_U8 nEnable;
    struct {
        struct {
            AX_U8 nFrameRateMode;
        } tSlowShutterParam;
    } tAeAlgAuto;
    AX_S32 unchanged;
};

AX_S32 AX_ISP_IQ_GetAeParam(AX_U8 pipe, AX_ISP_IQ_AE_PARAM_T *params);
AX_S32 AX_ISP_IQ_SetAeParam(AX_U8 pipe, const AX_ISP_IQ_AE_PARAM_T *params);
