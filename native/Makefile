CXX ?= g++
PYTHON ?= python3
PYTHON_CONFIG ?= $(PYTHON)-config
CXXFLAGS ?= -O3
KERNELS := libdoor_audio.so libdoor_echo.so libdoor_thumbnail.so libdoor_jpeg.so libdoor_annex_b.so libdoor_panel.so

.PHONY: all avc panel botmux check clean
all: $(KERNELS)

avc: libdoor_avc.so

panel: libdoor_panel.so

botmux: libdoor_botmux.so

libdoor_botmux.so: botmux/startup_memory.cpp
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -std=c++17 -Wall -Wextra -fPIC -shared -fno-exceptions -fno-rtti $< $(LDFLAGS) -Wl,-z,relro,-z,now -ldl -o $@.tmp
	mv -f $@.tmp $@

check: all
	cd .. && CAM_NATIVE=1 $(PYTHON) -B -c 'from native.audio import pcm, echo; from native.camera import thumbnail, jpeg, panel; from native.video import annex_b; assert all(m.AVAILABLE for m in (pcm, echo, thumbnail, jpeg, panel, annex_b)), "native kernel unavailable"'
	cd .. && CAM_NATIVE=0 $(PYTHON) -B -c 'from native.audio import pcm, echo; from native.camera import thumbnail, jpeg, panel; from native.video import annex_b; assert not any(m.AVAILABLE for m in (pcm, echo, thumbnail, jpeg, panel, annex_b)), "fallback did not disable native kernels"'

libdoor_audio.so: audio/audio.cpp
libdoor_echo.so: audio/echo.cpp
libdoor_echo.so: LDLIBS += -lspeexdsp
libdoor_thumbnail.so: camera/thumbnail.cpp
libdoor_jpeg.so: camera/jpeg.cpp
libdoor_jpeg.so: LDLIBS += -ljpeg
libdoor_annex_b.so: video/annex_b.cpp video/annex_b.hpp
libdoor_panel.so: camera/panel.cpp

# Replace the library atomically so a live process retains its loaded image.
$(KERNELS):
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -std=c++17 -Wall -Wextra -fPIC -shared $< $(LDFLAGS) -o $@.tmp $(LDLIBS)
	mv -f $@.tmp $@

libdoor_avc.so: video/maix_avc.cpp video/annex_b.hpp video/isp_lock.hpp video/ivps_capture.hpp video/jpeg_substream.hpp video/panel_preview.hpp \
	video/ivps_osd.hpp video/osd_tiles.hpp
	$(CXX) $(CPPFLAGS) $(shell $(PYTHON_CONFIG) --includes) $(CXXFLAGS) -std=c++17 -Wall -Wextra -fPIC -shared $< $(LDFLAGS) -pthread -ldl -o $@.tmp
	mv -f $@.tmp $@

clean:
	rm -f $(KERNELS) libdoor_avc.so libdoor_botmux.so $(addsuffix .tmp,$(KERNELS) libdoor_avc.so libdoor_botmux.so)
