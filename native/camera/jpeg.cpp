#include <csetjmp>
#include <cstddef>
#include <cstdio>
#include <new>

#include <jpeglib.h>
#include <jerror.h>

namespace {
constexpr int channels = 3;

struct Error {
    jpeg_error_mgr manager;
    std::jmp_buf jump;
};

struct Encoder {
    jpeg_compress_struct info;
    Error error;
    jpeg_destination_mgr destination;
};

void fail(j_common_ptr info) {
    auto* error = reinterpret_cast<Error*>(info->err);
    std::longjmp(error->jump, 1);
}

void init_destination(j_compress_ptr) {}
void finish_destination(j_compress_ptr) {}

boolean full_destination(j_compress_ptr info) {
    ERREXIT(info, JERR_BUFFER_SIZE);
    return FALSE;
}
}  // namespace

// Encode one packed RGB888 frame. A zero return indicates failure.
extern "C" std::size_t pineacam_encode_rgb(
    const unsigned char* rgb, std::size_t size, int width, int height, int quality,
    unsigned char* output, std::size_t capacity) noexcept {
    if (!rgb || width < 1 || width > 1280 || height < 1 || height > 720 ||
        size != static_cast<std::size_t>(width * height * channels) ||
        quality < 1 || quality > 100 || !output || !capacity) {
        return 0;
    }

    // Keep libjpeg's mutable state outside the setjmp stack frame.
    auto* encoder = new (std::nothrow) Encoder{};
    if (!encoder) {
        return 0;
    }
    auto* info = &encoder->info;
    info->err = jpeg_std_error(&encoder->error.manager);
    info->err->error_exit = fail;
    if (setjmp(encoder->error.jump)) {
        jpeg_destroy_compress(info);
        delete encoder;
        return 0;
    }

    jpeg_create_compress(info);
    encoder->destination = {
        output, capacity, init_destination, full_destination, finish_destination
    };
    info->dest = &encoder->destination;
    info->image_width = width;
    info->image_height = height;
    info->input_components = channels;
    info->in_color_space = JCS_RGB;
    jpeg_set_defaults(info);
    jpeg_set_quality(info, quality, TRUE);
    jpeg_start_compress(info, TRUE);
    while (info->next_scanline < info->image_height) {
        auto* row = const_cast<unsigned char*>(rgb + info->next_scanline * width * channels);
        jpeg_write_scanlines(info, &row, 1);
    }
    jpeg_finish_compress(info);

    const auto written = capacity - encoder->destination.free_in_buffer;
    jpeg_destroy_compress(info);
    delete encoder;
    return written;
}
