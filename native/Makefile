CXX ?= g++
PYTHON ?= python3
PYTHON_CONFIG ?= $(PYTHON)-config
CXXFLAGS ?= -O3
KERNELS := libdoor_audio.so libdoor_echo.so libdoor_thumbnail.so libdoor_jpeg.so

.PHONY: all avc check clean
all: $(KERNELS)

avc: libdoor_avc.so

check: all
	cd .. && CAM_NATIVE=1 $(PYTHON) -B -c 'from native.audio import pcm, echo; from native.camera import thumbnail, jpeg; assert all(m.AVAILABLE for m in (pcm, echo, thumbnail, jpeg)), "native kernel unavailable"'
	cd .. && CAM_NATIVE=0 $(PYTHON) -B -c 'from native.audio import pcm, echo; from native.camera import thumbnail, jpeg; assert not any(m.AVAILABLE for m in (pcm, echo, thumbnail, jpeg)), "fallback did not disable native kernels"'

libdoor_audio.so: audio/audio.cpp
libdoor_echo.so: audio/echo.cpp
libdoor_echo.so: LDLIBS += -lspeexdsp
libdoor_thumbnail.so: camera/thumbnail.cpp
libdoor_jpeg.so: camera/jpeg.cpp
libdoor_jpeg.so: LDLIBS += -ljpeg

# Replace the library atomically so a live process retains its loaded image.
$(KERNELS):
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -std=c++17 -Wall -Wextra -fPIC -shared $< $(LDFLAGS) -o $@.tmp $(LDLIBS)
	mv -f $@.tmp $@

libdoor_avc.so: video/maix_avc.cpp video/isp_lock.hpp video/ivps_capture.hpp video/jpeg_substream.hpp video/panel_preview.hpp \
	video/ivps_osd.hpp video/osd_tiles.hpp
	$(CXX) $(CPPFLAGS) $(shell $(PYTHON_CONFIG) --includes) $(CXXFLAGS) -std=c++17 -Wall -Wextra -fPIC -shared $< $(LDFLAGS) -pthread -ldl -o $@.tmp
	mv -f $@.tmp $@

clean:
	rm -f $(KERNELS) libdoor_avc.so $(addsuffix .tmp,$(KERNELS) libdoor_avc.so)
