#define PY_SSIZE_T_CLEAN
#define Py_LIMITED_API 0x030A0000
#include <Python.h>

#include "annex_b.hpp"
#include "isp_lock.hpp"
#include "ivps_capture.hpp"
#if defined(PINEACAM_USE_AX_OSD)
#include "ivps_osd.hpp"
#endif
#if defined(PINEACAM_USE_AX_PANEL)
#include "panel_preview.hpp"
#endif
#if defined(PINEACAM_USE_AX_IVPS_CAPTURE) && __has_include(<ax_venc_api.h>) && __has_include(<sys/uio.h>)
#include "jpeg_substream.hpp"
#endif

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <string>
#include <string_view>
#include <sys/socket.h>
#include <thread>
#include <time.h>
#include <utility>
#include <vector>

namespace {

constexpr std::size_t max_au_size = 4 * 1024 * 1024;
constexpr std::string_view start_code("\0\0\0\1", 4);
constexpr int fixed_bitrate = 4'000'000;

enum Stage : std::uint8_t {
    worker, encoder, camera, synthetic, annex_b, decoder, fps_lock, cadence,
    open_camera, read_initial_ae, set_fixed_ae, read_back_ae, camera_fps,
    first_read, start_encoder, first_encode,
    vin_source, configure_ivps, read_ivps,
    configure_preview, start_preview, configure_osd, update_osd,
};

struct Failure {
    char reason;
    std::uint8_t kind;
    Stage stage;
    std::uint16_t line;
};

struct StreamClosed {};

[[noreturn]] void fail(Stage stage, int line)
{
    std::uint8_t kind = 2;  // AVCWorkerError
    char reason = stage == decoder ? 'D' : 'E';
    if (PyErr_Occurred()) {
        kind = 0;
        if (PyErr_ExceptionMatches(PyExc_ImportError)) {
            reason = 'M';
            kind = 1;
        } else if (PyErr_ExceptionMatches(PyExc_TypeError)) {
            kind = 3;
        } else if (PyErr_ExceptionMatches(PyExc_ValueError)) {
            kind = 4;
        } else if (PyErr_ExceptionMatches(PyExc_OSError)) {
            kind = 5;
        } else if (PyErr_ExceptionMatches(PyExc_RuntimeError)) {
            kind = 6;
        }
        PyErr_Clear();
    }
    throw Failure{reason, kind, stage, static_cast<std::uint16_t>(line)};
}

void require(bool ok, Stage stage, int line)
{
    if (!ok || PyErr_Occurred())
        fail(stage, line);
}

#define REQUIRE(expr, stage) require(static_cast<bool>(expr), stage, __LINE__)

class Ref {
public:
    explicit Ref(PyObject *value = nullptr) : value_(value) {}
    ~Ref() { Py_XDECREF(value_); }
    Ref(const Ref &) = delete;
    Ref &operator=(const Ref &) = delete;
    Ref(Ref &&other) noexcept : value_(std::exchange(other.value_, nullptr)) {}
    Ref &operator=(Ref &&other) noexcept
    {
        if (this != &other) {
            Py_XDECREF(value_);
            value_ = std::exchange(other.value_, nullptr);
        }
        return *this;
    }

    PyObject *get() const { return value_; }
    explicit operator bool() const { return value_ != nullptr; }

private:
    PyObject *value_;
};

Ref attr(const Ref &object, const char *name, Stage stage)
{
    Ref value(PyObject_GetAttrString(object.get(), name));
    REQUIRE(value, stage);
    return value;
}

Ref import_module(const char *name, Stage stage)
{
    Ref module(PyImport_ImportModule(name));
    REQUIRE(module, stage);
    return module;
}

Ref call(const Ref &function, Ref args, Stage stage, Ref kwargs = Ref())
{
    REQUIRE(args, stage);
    Ref result(PyObject_Call(function.get(), args.get(), kwargs.get()));
    REQUIRE(result, stage);
    return result;
}

Ref method(const Ref &object, const char *name, Stage stage)
{
    auto function = attr(object, name, stage);
    return call(function, Ref(PyTuple_New(0)), stage);
}

bool truth(const Ref &object, Stage stage)
{
    const int value = PyObject_IsTrue(object.get());
    REQUIRE(value >= 0, stage);
    return value != 0;
}

long integer(const Ref &object, const char *name, Stage stage)
{
    auto result = method(object, name, stage);
    const long value = PyLong_AsLong(result.get());
    REQUIRE(!PyErr_Occurred(), stage);
    return value;
}

bool equal(const Ref &left, const Ref &right, Stage stage)
{
    const int same = PyObject_RichCompareBool(left.get(), right.get(), Py_EQ);
    REQUIRE(same >= 0, stage);
    return same != 0;
}

class Camera {
public:
    Camera() = default;
    ~Camera()
    {
        if (value) {
            Ref close(PyObject_GetAttrString(value.get(), "close"));
            Ref args(PyTuple_New(0));
            if (close && args)
                Ref result(PyObject_Call(close.get(), args.get(), nullptr));
            // Driver teardown cannot be reported as a new frame.
            PyErr_Clear();
        }
    }

    Ref value;
};

bool send_bytes(int fd, const void *bytes, std::size_t size)
{
    auto data = static_cast<const char *>(bytes);
    while (size > 0) {
        const auto written = ::send(fd, data, size, MSG_NOSIGNAL);
        if (written < 0 && errno == EINTR)
            continue;
        if (written <= 0)
            return false;
        data += written;
        size -= static_cast<std::size_t>(written);
    }
    return true;
}

bool request_frame(int fd)
{
    char command;
    ssize_t size;
    do {
        size = ::recv(fd, &command, 1, 0);
    } while (size < 0 && errno == EINTR);
    return size == 1 && command == 'N';
}

void append_int(std::string &packet, std::uint64_t value, int bytes)
{
    for (int index = bytes - 1; index >= 0; --index)
        packet.push_back(static_cast<char>((value >> (index * 8)) & 0xff));
}

void append_double(std::string &packet, double value)
{
    static_assert(sizeof(double) == sizeof(std::uint64_t));
    std::uint64_t bits;
    std::memcpy(&bits, &value, sizeof(bits));
    append_int(packet, bits, 8);
}

int send_failure(int fd, Failure failure)
{
    const std::uint8_t packet[] = {
        '!', static_cast<std::uint8_t>(failure.reason), failure.kind, failure.stage,
        static_cast<std::uint8_t>(failure.line >> 8), static_cast<std::uint8_t>(failure.line),
    };
    send_bytes(fd, packet, sizeof(packet));
    return 1;
}

double monotonic()
{
    timespec stamp{};
    ::clock_gettime(CLOCK_MONOTONIC, &stamp);
    return static_cast<double>(stamp.tv_sec) + stamp.tv_nsec * 1e-9;
}

std::string_view bytes_view(const Ref &bytes, Stage stage)
{
    char *data = nullptr;
    Py_ssize_t size = 0;
    REQUIRE(PyBytes_AsStringAndSize(bytes.get(), &data, &size) == 0 && size >= 0, stage);
    return {data, static_cast<std::size_t>(size)};
}

Ref frame_bytes(const Ref &frame, Stage stage)
{
    auto data = method(frame, "to_bytes", stage);
    Ref bytes(PyObject_Bytes(data.get()));
    REQUIRE(bytes, stage);
    return bytes;
}

struct Nalu {
    int type;
    std::string_view data;
};

struct Normalized {
    std::string_view data;
    bool keyframe;
};

class AnnexB {
public:
    // The returned view borrows the live packet or the normalization scratch
    // buffer. The caller sends synchronously before releasing either one.
    Normalized normalize(std::string_view payload)
    {
        using pineacam::video::find_start;
        auto current = find_start(payload, 0);
        REQUIRE(current.marker < payload.size() &&
                payload.find_first_not_of('\0') >= current.marker, annex_b);

        std::vector<Nalu> units;
        bool keyframe = false;
        bool picture = false;
        while (current.marker < payload.size()) {
            const auto next = find_start(payload, current.data);
            REQUIRE(current.data < next.marker, annex_b);
            const auto header = static_cast<unsigned char>(payload[current.data]);
            REQUIRE((header & 0x80) == 0, annex_b);
            const int type = header & 31;
            // Common case: one already-normalized P slice, no header updates.
            if (started_ && type == 1 && current.marker == 0 &&
                current.data == start_code.size() && next.marker == payload.size())
                return {payload, false};
            const auto nal = payload.substr(current.data, next.marker - current.data);
            if (type == 7)
                sps_ = nal;
            if (type == 8)
                pps_ = nal;
            units.push_back({type, nal});
            if (type == 5)
                keyframe = true;
            if (type >= 1 && type <= 5)
                picture = true;
            current = next;
        }

        if (!picture || (!started_ && !keyframe))
            return {};
        data.clear();
        if (keyframe) {
            REQUIRE(!sps_.empty() && !pps_.empty(), annex_b);
            for (const auto &nal : units)
                if (nal.type == 9)
                    append(nal.data);
            append(sps_);
            append(pps_);
        }
        for (const auto &nal : units)
            if (!keyframe || (nal.type != 7 && nal.type != 8 && nal.type != 9))
                append(nal.data);
        started_ = true;
        return {data, keyframe};
    }

private:
    std::string data;

    void append(std::string_view nal)
    {
        REQUIRE(nal.size() + start_code.size() <= max_au_size - data.size(), annex_b);
        data.append(start_code);
        data.append(nal);
    }

    std::string sps_;
    std::string pps_;
    bool started_ = false;
};

std::vector<Ref> make_synthetic(const Ref &image, const Ref &format, int width, int height)
{
    constexpr unsigned char colors[] = {40, 80, 120, 160, 200, 220, 145, 60};
    const std::size_t y_size = static_cast<std::size_t>(width) * height;
    const auto from_bytes = attr(image, "from_bytes", synthetic);
    std::vector<Ref> frames;
    for (std::size_t phase = 0; phase < 4; ++phase) {
        std::string data(y_size + y_size / 2, static_cast<char>(128));
        for (int x = 0; x < width; ++x)
            data[x] = static_cast<char>(colors[(x * 8 / width + phase) % 8]);
        for (int row = 1; row < height; ++row)
            std::memcpy(data.data() + row * width, data.data(), width);
        Ref sample(PyBytes_FromStringAndSize(data.data(), data.size()));
        REQUIRE(sample, synthetic);
        frames.push_back(call(
            from_bytes, Ref(Py_BuildValue("(iiOO)", width, height, format.get(), sample.get())),
            synthetic, Ref(Py_BuildValue("{s:O}", "copy", Py_True))));
    }
    return frames;
}

Ref read_camera(const Ref &read, Stage stage)
{
    for (int attempt = 0; attempt < 3; ++attempt) {
        auto frame = call(read, Ref(PyTuple_New(0)), stage,
                          Ref(Py_BuildValue("{s:i}", "block_ms", 500)));
        if (frame.get() != Py_None)
            return frame;
    }
    fail(stage, __LINE__);
}

void validate_camera_image(const Ref &frame, int width, int height, const Ref &format, Stage stage)
{
    REQUIRE(integer(frame, "width", stage) == width && integer(frame, "height", stage) == height &&
            equal(method(frame, "format", stage), format, stage), stage);
}

bool send_access_unit(int fd, const Normalized &unit, double at, double capture_at,
                      std::uint64_t captured, std::uint64_t encoded, double elapsed,
                      double device_fps, int fps, const pineacam::video::IvpsFrameTiming &timing)
{
    std::string header;
    header.reserve(timing.read_return_at > 0 ? 91 : 58);
    if (timing.read_return_at > 0) {
        header.push_back('T');
        append_double(header, timing.read_return_at);
        append_double(header, timing.copy_done_at);
        append_int(header, timing.sequence, 8);
        append_int(header, timing.pts, 8);
    }
    header.push_back('A');
    append_int(header, unit.data.size(), 4);
    append_double(header, at);
    append_double(header, capture_at);
    append_int(header, unit.keyframe, 1);
    append_int(header, captured, 8);
    append_int(header, encoded, 8);
    append_double(header, elapsed);
    append_double(header, device_fps);
    append_int(header, fps, 4);
    return send_bytes(fd, header.data(), header.size()) &&
           send_bytes(fd, unit.data.data(), unit.data.size());
}

void encode_stream(int fd, int width, int height, int fps, int bitrate, int gop,
                   bool use_synthetic, int jpeg_fd, Camera &source, Ref &device)
{
    if (!request_frame(fd))
        return;

    Stage current_stage = worker;
    auto report = [&](Stage stage) {
        if (current_stage == stage)
            return;
        current_stage = stage;
        const std::uint8_t packet[] = {'S', stage};
        if (!send_bytes(fd, packet, sizeof(packet)))
            throw StreamClosed{};
    };

    REQUIRE(64 <= width && width <= 1920 && width % 16 == 0 &&
            64 <= height && height <= 1080 && height % 2 == 0 &&
            1 <= fps && fps <= 30 && (use_synthetic || fps == 30) &&
            bitrate == fixed_bitrate && 1 <= gop && gop <= fps * 2, encoder);
    const auto maix = import_module("maix", encoder);
    const auto image = attr(maix, "image", encoder);
    const auto video = attr(maix, "video", encoder);
    const auto formats = attr(image, "Format", encoder);
    const auto format = attr(formats, "FMT_YVU420SP", encoder);
    std::vector<Ref> samples;
    double device_fps = 0;
    int camera_width = width;
    int camera_height = height;
#if defined(PINEACAM_USE_AX_IVPS_CAPTURE)
    pineacam::video::IvpsCapture ivps;
#if defined(PINEACAM_USE_AX_OSD)
    pineacam::video::IvpsOsd overlay;
#endif
#if defined(PINEACAM_USE_AX_PANEL)
    pineacam::video::PanelPreview panel;
#endif
    const bool use_ivps = !use_synthetic && width == ivps.width && height == ivps.height;
    if (use_ivps) {
        camera_width = 320;
        camera_height = 240;
    }
#endif
#ifdef PINEACAM_JPEG_SUBSTREAM
    pineacam::video::JpegSubstream jpeg;
    constexpr int jpeg_width = 640;
    constexpr int jpeg_height = 360;
    bool preview_ready = false;
    REQUIRE(jpeg_fd < 0 || jpeg_fd != fd, configure_preview);
    if (jpeg_fd >= 0 && !use_ivps) {
        pineacam::video::jpeg_unavailable(jpeg_fd, 'U');
        jpeg_fd = -1;
    }
#else
    REQUIRE(jpeg_fd < 0, configure_preview);
#endif
    if (use_synthetic) {
        samples = make_synthetic(image, format, width, height);
    } else {
        report(open_camera);
        const auto module = attr(maix, "camera", open_camera);
        source.value = call(attr(module, "Camera", open_camera),
                            Ref(Py_BuildValue("(iiO)", camera_width, camera_height, format.get())), open_camera,
                            Ref(Py_BuildValue("{s:i}", "fps", fps)));
        REQUIRE(truth(method(source.value, "is_opened", open_camera), open_camera), open_camera);
        report(read_initial_ae);
        const auto locked = pineacam::video::lock_camera_fps(source.value.get(), fps,
            [&](pineacam::video::AeWriteStep step) {
                report(step == pineacam::video::AeWriteStep::setting ? set_fixed_ae : read_back_ae);
            });
        REQUIRE(locked, current_stage);
        report(read_back_ae);
        REQUIRE(pineacam::video::verify_camera_fps(source.value.get(), fps), read_back_ae);
        report(camera_fps);
        device_fps = PyFloat_AsDouble(method(source.value, "fps", camera_fps).get());
        REQUIRE(!PyErr_Occurred() && std::isfinite(device_fps) &&
                std::abs(device_fps - fps) <= 0.5, camera_fps);
#if defined(PINEACAM_USE_AX_IVPS_CAPTURE)
        if (use_ivps) {
            report(vin_source);
            const bool native_source = ivps.find_source();
            if (ivps.source_width && ivps.source_height &&
                ivps.source_width <= 8192 && ivps.source_height <= 4320) {
                std::string source_size("V");
                append_int(source_size, ivps.source_width, 4);
                append_int(source_size, ivps.source_height, 4);
                if (!send_bytes(fd, source_size.data(), source_size.size()))
                    throw StreamClosed{};
            }
            REQUIRE(native_source, vin_source);
            report(configure_ivps);
            const int failure_line = ivps.configure(integer(source.value, "get_channel", configure_ivps),
                                                    camera_width, camera_height);
            require(failure_line == 0, configure_ivps, failure_line);
        }
#endif
#ifdef PINEACAM_JPEG_SUBSTREAM
        if (jpeg_fd >= 0) {
            report(configure_preview);
            const auto preview = ivps.configure_preview(jpeg_width, jpeg_height);
            if (!preview.primary_ready)
                fail(configure_preview, preview.failure_line);
            preview_ready = preview.failure_line == 0;
            if (!preview_ready) {
                PyErr_Clear();
                const std::uint8_t packet[] = {
                    '!', 'P', static_cast<std::uint8_t>(preview.failure_line >> 8),
                    static_cast<std::uint8_t>(preview.failure_line),
                };
                ::send(jpeg_fd, packet, sizeof(packet), MSG_DONTWAIT | MSG_NOSIGNAL);
            }
        }
#endif
    }

#if defined(PINEACAM_USE_AX_OSD)
    if (use_ivps) {
        report(configure_osd);
        const int line = overlay.start(ivps);
        require(line == 0, configure_osd, line);
    }
#endif
    const Stage init_encoder = use_synthetic ? encoder : start_encoder;
    if (!use_synthetic)
        report(init_encoder);
    const auto types = attr(video, "VideoType", init_encoder);
    const auto type = attr(types, "VIDEO_H264_CBR", init_encoder);
    device = call(
        attr(video, "Encoder", init_encoder), Ref(PyTuple_New(0)), init_encoder,
        Ref(Py_BuildValue("{s:s,s:i,s:i,s:O,s:O,s:i,s:i,s:i,s:O,s:O}",
                         "path", "", "width", width, "height", height, "format", format.get(),
                         "type", type.get(), "framerate", fps, "gop", gop, "bitrate", bitrate,
                         "capture", Py_False, "block", Py_True)));
    const auto encode = attr(device, "encode", init_encoder);
#ifdef PINEACAM_JPEG_SUBSTREAM
    if (preview_ready) {
        report(start_preview);
        if (!jpeg.start(ivps.sdk(), jpeg_fd, ivps.group(), ivps.preview_channel, jpeg_width, jpeg_height)) {
            preview_ready = false;
            REQUIRE(ivps.stop_preview(), start_preview);
        }
    }
#endif
    Ref read;
#if defined(PINEACAM_USE_AX_IVPS_CAPTURE)
    Ref image_copy_options;
#endif
    if (!use_synthetic) {
#if defined(PINEACAM_USE_AX_IVPS_CAPTURE)
        if (use_ivps) {
            report(read_ivps);
            read = attr(image, "from_bytes", read_ivps);
        } else
#endif
        {
            report(first_read);
            read = attr(source.value, "read", first_read);
        }
    }
    AnnexB normalizer;
    std::uint64_t captured = 0;
    std::uint64_t encoded = 0;
    double next_sample = monotonic();
    double last_fps_check = 0;

    do {
        bool ready = false;
        for (int count = 0; count < std::max(8, 2 * gop); ++count) {
            pineacam::video::IvpsFrameTiming timing;
#if defined(PINEACAM_USE_AX_IVPS_CAPTURE)
            Ref backing;
#endif
            Ref frame;
            PyObject *pixels;
#ifdef PINEACAM_JPEG_SUBSTREAM
            if (preview_ready && jpeg.failed()) {
                preview_ready = false;
                REQUIRE(ivps.stop_preview(), configure_preview);
            }
#endif
            if (use_synthetic) {
                const auto delay = next_sample - monotonic();
                if (delay > 0)
                    std::this_thread::sleep_for(std::chrono::duration<double>(delay));
                pixels = samples[(captured / 8) % samples.size()].get();
            } else {
#if defined(PINEACAM_USE_AX_IVPS_CAPTURE)
                if (use_ivps) {
                    if (encoded == 0)
                        report(read_ivps);
                    backing = Ref(PyBytes_FromStringAndSize(nullptr, ivps.byte_count));
                    REQUIRE(backing, read_ivps);
                    auto destination = PyBytes_AsString(backing.get());
                    REQUIRE(destination, read_ivps);
                    const int failure_line = ivps.read_frame(destination, timing, monotonic);
                    require(failure_line == 0, read_ivps, failure_line);
#if defined(PINEACAM_USE_AX_OSD)
                    const int osd_line = overlay.observe(timing.read_return_at);
                    require(osd_line == 0, update_osd, osd_line);
#endif
#if defined(PINEACAM_USE_AX_PANEL)
                    panel.offer(destination, timing.read_return_at);
#endif
                    const bool first_image = !image_copy_options;
                    if (first_image) {
                        // MaixPy 4.12.6 borrows the result of PyBytes_FromObject.
                        // Keep the backing alive through Image destruction and use a
                        // copy if this interpreter would give the caster a temporary.
                        const Ref cast_source(PyBytes_FromObject(backing.get()));
                        REQUIRE(cast_source, read_ivps);
                        PyObject *copy = cast_source.get() == backing.get() ? Py_False : Py_True;
                        image_copy_options = Ref(Py_BuildValue("{s:O}", "copy", copy));
                        REQUIRE(image_copy_options, read_ivps);
                    }
                    frame = call(read, Ref(Py_BuildValue("(iiOO)", width, height, format.get(), backing.get())),
                                 read_ivps, Ref(Py_NewRef(image_copy_options.get())));
                    if (first_image)
                        validate_camera_image(frame, width, height, format, read_ivps);
                } else
#endif
                {
                    const Stage read_stage = encoded == 0 ? first_read : camera;
                    if (read_stage == first_read)
                        report(first_read);
                    frame = read_camera(read, read_stage);
                    validate_camera_image(frame, width, height, format, read_stage);
                }
                pixels = frame.get();
            }
            const double capture_at = monotonic();
            ++captured;
            if (!use_synthetic) {
                if (captured == 1) {
                    last_fps_check = capture_at;
                } else if (capture_at - last_fps_check >= 3.0) {
                    REQUIRE(pineacam::video::verify_camera_fps(source.value.get(), fps), fps_lock);
                    last_fps_check = capture_at;
                }
            }
            const Stage encode_stage = !use_synthetic && encoded == 0 ? first_encode : encoder;
            if (encode_stage == first_encode)
                report(first_encode);
            const double started = monotonic();
            const auto packet = call(encode, Ref(Py_BuildValue("(O)", pixels)), encode_stage);
            const double at = monotonic();
            if (use_synthetic)
                next_sample = std::max(next_sample + 1.0 / fps, at);

            if (packet.get() == Py_None ||
                !truth(method(packet, "is_valid", encode_stage), encode_stage))
                continue;
            const auto size = integer(packet, "size", encode_stage);
            REQUIRE(size > 0 && static_cast<std::size_t>(size) <= max_au_size, encode_stage);
            const auto bytes = frame_bytes(packet, encode_stage);
            const auto data = bytes_view(bytes, encode_stage);
            REQUIRE(data.size() == static_cast<std::size_t>(size), encode_stage);
            const auto unit = normalizer.normalize(data);
            if (unit.data.empty())
                continue;
            if (!send_access_unit(fd, unit, at, capture_at, captured, ++encoded,
                                  at - started, device_fps, fps, timing))
                return;
            ready = true;
            break;
        }
        REQUIRE(ready, !use_synthetic && encoded == 0 ? first_encode : encoder);
    } while (request_frame(fd));
}

std::size_t align_up(std::size_t value, std::size_t alignment)
{
    return (value + alignment - 1) / alignment * alignment;
}

bool valid_yuv(std::string_view data, std::size_t width, std::size_t height)
{
    // SDK images may expose the aligned VDEC allocation rather than only visible rows.
    bool size_matches = false;
    for (const auto stride : {width, align_up(width, 16), align_up(width, 64)})
        for (const auto rows : {height, align_up(height, 16)})
            if (data.size() == stride * rows * 3 / 2)
                size_matches = true;
    return size_matches && data.find_first_not_of('\0') != std::string_view::npos;
}

void decode_stream(int fd, const char *path, int max_frames)
{
    REQUIRE(max_frames > 0 && max_frames <= 300, decoder);
    const double started = monotonic();
    const auto maix = import_module("maix", decoder);
    const auto image = attr(maix, "image", decoder);
    const auto video = attr(maix, "video", decoder);
    const auto formats = attr(image, "Format", decoder);
    const auto nv21 = attr(formats, "FMT_YVU420SP", decoder);
    const auto nv12 = attr(formats, "FMT_YUV420SP", decoder);
    int frames = 0;
    long width = 0;
    long height = 0;
    int layout = 0;
    int empty = 0;
    {
        const auto device = call(
            attr(video, "Decoder", decoder), Ref(Py_BuildValue("(s)", path)), decoder,
            Ref(Py_BuildValue("{s:O}", "format", nv21.get())));
        while (frames < max_frames) {
            const auto context = method(device, "decode_video", decoder);
            if (context.get() == Py_None)
                break;
            const auto pixels = method(context, "image", decoder);
            if (pixels.get() == Py_None) {
                REQUIRE(++empty < 4, decoder);
                continue;
            }
            empty = 0;
            const auto fw = integer(pixels, "width", decoder);
            const auto fh = integer(pixels, "height", decoder);
            REQUIRE(fw > 0 && fw <= 4096 && fw % 2 == 0 &&
                    fh > 0 && fh <= 2160 && fh % 2 == 0, decoder);
            const auto format = method(pixels, "format", decoder);
            const int fl = equal(format, nv21, decoder) ? 21 : (equal(format, nv12, decoder) ? 12 : 0);
            REQUIRE(fl != 0, decoder);
            REQUIRE(frames == 0 || (fw == width && fh == height && fl == layout), decoder);
            const auto bytes = frame_bytes(pixels, decoder);
            REQUIRE(valid_yuv(bytes_view(bytes, decoder), fw, fh), decoder);
            width = fw;
            height = fh;
            layout = fl;
            ++frames;
        }
    }
    REQUIRE(frames > 0, decoder);
    std::string reply("D");
    append_int(reply, frames, 4);
    append_int(reply, width, 4);
    append_int(reply, height, 4);
    append_double(reply, monotonic() - started);
    append_int(reply, layout, 1);
    send_bytes(fd, reply.data(), reply.size());
}

int run_encoder(int fd, int width, int height, int fps, int bitrate, int gop,
                int synthetic_input, int jpeg_fd)
{
    // Report the failure before releasing either driver. Teardown may fail or block.
    Camera source;
    Ref device;
    try {
        encode_stream(fd, width, height, fps, bitrate, gop, synthetic_input != 0, jpeg_fd, source, device);
        return 0;
    } catch (const StreamClosed &) {
        return 0;
    } catch (const Failure &error) {
        return send_failure(fd, error);
    } catch (...) {
        PyErr_Clear();
        return send_failure(fd, {'E', 0, encoder, 0});
    }
}

}  // namespace

extern "C" int door_avc_encode(int fd, int width, int height, int fps, int bitrate,
                               int gop, int synthetic_input)
{
    return run_encoder(fd, width, height, fps, bitrate, gop, synthetic_input, -1);
}

#ifdef PINEACAM_JPEG_SUBSTREAM
extern "C" int door_avc_encode_with_jpeg(int fd, int width, int height, int fps, int bitrate,
                                         int gop, int synthetic_input, int jpeg_fd)
{
    return run_encoder(fd, width, height, fps, bitrate, gop, synthetic_input, jpeg_fd);
}
#endif

extern "C" int door_avc_decode(int fd, const char *path, int max_frames)
{
    try {
        decode_stream(fd, path, max_frames);
        return 0;
    } catch (const Failure &error) {
        return send_failure(fd, error);
    } catch (...) {
        PyErr_Clear();
        return send_failure(fd, {'D', 0, decoder, 0});
    }
}
