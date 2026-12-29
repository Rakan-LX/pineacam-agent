#pragma once

#include <Python.h>

#if defined(PINEACAM_USE_AX_ISP)
#include <ax_isp_3a_api.h>
#include <dlfcn.h>
#endif

namespace pineacam::video {

enum class AeWriteStep { setting, readback };

namespace isp {

#if defined(PINEACAM_USE_AX_ISP)

// MaixCAM2's single Camera owns ISP pipe 0. Its VPSS channel ID is separate.
constexpr AX_U8 pipe_id = 0;
constexpr AX_U8 fixed_frame_rate = 0;

class LoadedMaix {
public:
    LoadedMaix() = default;
    LoadedMaix(const LoadedMaix &) = delete;
    LoadedMaix &operator=(const LoadedMaix &) = delete;

    ~LoadedMaix()
    {
        if (handle_)
            dlclose(handle_);
    }

    bool open()
    {
        PyObject *module = PyImport_ImportModule("maix._maix");
        if (!module)
            return false;
        PyObject *path = PyModule_GetFilenameObject(module);
        Py_DECREF(module);
        if (!path)
            return false;
        PyObject *encoded = PyUnicode_EncodeFSDefault(path);
        Py_DECREF(path);
        if (!encoded)
            return false;
        const char *filename = PyBytes_AsString(encoded);
        if (filename)
            handle_ = dlopen(filename, RTLD_NOLOAD | RTLD_NOW);
        Py_DECREF(encoded);
        if (!handle_ && !PyErr_Occurred())
            PyErr_SetString(PyExc_RuntimeError, "Cannot resolve the in-use MaixPy ISP library");
        return handle_ != nullptr;
    }

    template <typename Function>
    Function symbol(const char *name) const
    {
        auto address = dlsym(handle_, name);
        if (!address)
            PyErr_Format(PyExc_RuntimeError, "MaixPy ISP is missing %s", name);
        return reinterpret_cast<Function>(address);
    }

private:
    void *handle_ = nullptr;
};

inline bool check_status(AX_S32 status, const char *operation)
{
    if (status == 0)
        return true;
    PyErr_Format(PyExc_RuntimeError, "%s on the MaixCAM2 ISP pipe failed (%d)", operation,
                 static_cast<int>(status));
    return false;
}

template <typename Progress>
bool configure(PyObject *camera, int fps, bool apply, const Progress &progress)
{
    if (!camera || fps < 1 || fps > 30) {
        PyErr_SetString(PyExc_ValueError, "Fixed ISP timing requires an open camera and 1 to 30 fps");
        return false;
    }
    PyObject *opened = PyObject_CallMethod(camera, "is_opened", nullptr);
    if (!opened)
        return false;
    const int is_open = PyObject_IsTrue(opened);
    Py_DECREF(opened);
    if (is_open != 1) {
        if (is_open == 0)
            PyErr_SetString(PyExc_RuntimeError, "Cannot access the ISP before opening the camera");
        return false;
    }

    LoadedMaix sdk;
    if (!sdk.open())
        return false;
    auto get = sdk.symbol<decltype(&AX_ISP_IQ_GetAeParam)>("AX_ISP_IQ_GetAeParam");
    if (!get)
        return false;
    AX_ISP_IQ_AE_PARAM_T params{};
    if (!check_status(get(pipe_id, &params), "Reading AE parameters"))
        return false;

    const auto ae_enabled = params.nEnable;
    const auto mode = params.tAeAlgAuto.tSlowShutterParam.nFrameRateMode;
    if (apply && mode != fixed_frame_rate) {
        progress(AeWriteStep::setting);
        auto set = sdk.symbol<decltype(&AX_ISP_IQ_SetAeParam)>("AX_ISP_IQ_SetAeParam");
        if (!set)
            return false;
        params.tAeAlgAuto.tSlowShutterParam.nFrameRateMode = fixed_frame_rate;
        if (!check_status(set(pipe_id, &params), "Setting fixed AE frame timing"))
            return false;
        progress(AeWriteStep::readback);
        params = {};
        if (!check_status(get(pipe_id, &params), "Reading back AE parameters"))
            return false;
    }
    if (params.tAeAlgAuto.tSlowShutterParam.nFrameRateMode != fixed_frame_rate ||
        params.nEnable != ae_enabled) {
        PyErr_SetString(PyExc_RuntimeError, "ISP did not confirm fixed frame timing with the existing AE mode");
        return false;
    }
    return true;
}

#else

template <typename Progress>
bool configure(PyObject *, int, bool, const Progress &)
{
    PyErr_SetString(PyExc_RuntimeError, "Fixed ISP timing requires a build with the matching MaixCAM2 Linux MSP headers");
    return false;
}

#endif

}  // namespace isp

// Both functions require the GIL and the active single-camera session. The
// requested sensor/output rate is set at Camera construction and measured in
// the capture path. These calls control or check the ISP slow-shutter policy.
template <typename Progress>
bool lock_camera_fps(PyObject *camera, int fps, const Progress &progress)
{
    return isp::configure(camera, fps, true, progress);
}

inline bool verify_camera_fps(PyObject *camera, int fps)
{
    return isp::configure(camera, fps, false, [](AeWriteStep) {});
}

}  // namespace pineacam::video
