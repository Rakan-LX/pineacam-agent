"""Yingmen's 640x480 foreground UI. No camera ownership or business policy here."""

from datetime import date
from functools import lru_cache
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ui.board_state import UIFrameState


WIDTH, HEIGHT = 640, 480
# Full 16:9 preview from the existing NV21 feed. No stretch or center crop.
VIDEO = (15, 16, 528, 297)
_BG = (1, 12, 24)
_TEXT = (251, 248, 241)
_MUTED = (164, 195, 218)
_MINT = (66, 244, 221)
_DIM = (100, 133, 154)
_RESAMPLE = getattr(Image, "Resampling", Image)

_FONT_PATHS = (
    os.environ.get("PINEA_FONT", ""),
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/system/fonts/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


@lru_cache(maxsize=16)
def _font(size):
    for path in _FONT_PATHS:
        if path and Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _line(draw, text, x, y, size, *, color=_TEXT, center=False, bold=False, width=366):
    """Align actual glyph bounds, including CJK fonts with different ascenders."""
    if not text:
        return
    # Bound width independently of character count, even for unusually wide glyphs.
    while True:
        font = _font(size)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        if right - left <= width or size <= 10:
            break
        size -= 1
    x -= left + ((right - left) // 2 if center else 0)
    y -= (top + bottom) // 2
    if bold:
        draw.text((x + 1, y), text, font=font, fill=color)
    draw.text((x, y), text, font=font, fill=color)


@lru_cache(maxsize=8)
def _icon(kind):
    """Supersample small outline icons once, away from the camera path."""
    img = Image.new("RGB", (80, 80), _BG)
    d = ImageDraw.Draw(img)
    c = _DIM if kind in ("offline", "unknown") else _MINT
    if kind in ("wifi", "offline", "unknown"):
        for radius in (42, 26):
            d.arc((40 - radius, 57 - radius, 40 + radius, 57 + radius), 222, 318, c, 8)
        d.ellipse((34, 51, 46, 63), fill=c)
        if kind == "offline":
            d.line((10, 12, 69, 71), _BG, 13)
            d.line((10, 12, 69, 71), c, 5)
    elif kind == "speaker":
        d.line([(9, 30), (23, 30), (40, 16), (40, 64), (23, 50), (9, 50), (9, 28)], c, 5)
        for radius in (16, 27):
            d.arc((43 - radius, 40 - radius, 43 + radius, 40 + radius), -60, 60, c, 5)
    else:
        d.rounded_rectangle((27, 6, 53, 49), 13, outline=c, width=5)
        d.arc((16, 11, 64, 60), 0, 180, c, 5)
        d.line((40, 60, 40, 72), c, 5)
        d.line((27, 72, 53, 72), c, 5)
        if kind == "muted":
            d.line((9, 72, 71, 7), _BG, 13)
            d.line((9, 72, 71, 7), c, 5)
    return img.resize((20, 20), _RESAMPLE.LANCZOS)


def _portrait(pose, listening):
    # Quantize to actual pixels. The bounded cache holds no visitor data.
    return _face_sprite(
        round(13 * pose.look_x), round(15 * pose.look_y), round(12 * pose.width_scale),
        max(2, round(25 * pose.open_l * pose.height_scale)),
        max(2, round(25 * pose.open_r * pose.height_scale)),
        round(4 * pose.glow), round(10 * pose.smile), pose.happy_arc > .55, listening,
    )


@lru_cache(maxsize=32)
def _face_sprite(dx, dy, rx, left, right, brightness, smile, happy, listening):
    """Draw only the small animated face at 2x resolution."""
    img = Image.new("RGB", (240, 132), _BG)
    eyes = Image.new("L", img.size)
    ink = ImageDraw.Draw(eyes)
    cx, cy = 120 + dx, 65 + dy
    positions = ((cx - 33, left), (cx + 33, right))
    for x, ry in positions:
        if happy:
            ink.arc((x - 14, cy - 10, x + 14, cy + 18), 188, 352, 255, 7)
        else:
            ink.rounded_rectangle((x - rx, cy - ry, x + rx, cy + ry), min(rx, ry), fill=255)
    glow = eyes.filter(ImageFilter.GaussianBlur(9))
    img.paste((2, 48 + 8 * brightness, 62), mask=glow)
    img.paste((36, 239, 220), mask=eyes)
    d = ImageDraw.Draw(img)
    for x, ry in positions:
        if ry >= 11 and not happy:
            d.line((x - 6, cy - ry + 9, x - 2, cy - ry + 6), (207, 255, 252), 3)
        if listening:
            d.arc((x - 11, cy - 36, x + 11, cy - 20), 197, 343, _MINT, 3)
    for x in (cx - 66, cx - 59, cx + 56, cx + 63):
        d.line((x, cy + 26, x + 4, cy + 20), _MINT, 2)
    if listening:
        for radius in (13, 21):
            d.arc((42 - radius, cy - radius, 42 + radius, cy + radius), 122, 238, _MINT, 2)
            d.arc((198 - radius, cy - radius, 198 + radius, cy + radius), -58, 58, _MINT, 2)
    if smile >= 5 and not happy:
        d.ellipse((cx - 7, cy + 26, cx + 7, cy + 29 + smile * 3 // 2), outline=_MINT, width=3)
    else:
        d.arc((cx - 10, cy + 24, cx + 10, cy + 35 + smile // 2), 20, 160, _MINT, 3)
    return img.resize((120, 66), _RESAMPLE.LANCZOS)


def _wave(draw, state):
    """Activity animation, deliberately independent of microphone samples."""
    levels = state.wave
    for i in range(37):
        u = i * (len(levels) - 1) / 36
        j = int(u)
        level = levels[j] + (levels[min(j + 1, len(levels) - 1)] - levels[j]) * (u - j)
        if state.phase == "listening":
            # Give the gently moving envelope a few separate peaks at LCD resolution.
            pulse = max(0, 1 - abs(i - 5) / 4, 1 - abs(i - 29) / 4)
            height = max((level - .1) * 35, pulse * (7 + 6 * levels[8]))
        else:
            height = (level - .1) * 21
        r = max(1, min(19, round(height * (1 if i % 2 == 0 else .79))))
        x = 254 + round(7.4 * i)
        draw.line((x, 417 - r, x, 417 + r), _MINT)
        draw.line((x, 418 - r, x, 416 + r), _MINT, width=3)


class BoardRenderer:
    """Cache only the current static layout. A video frame never enters the cache."""

    def __init__(self, width: int = WIDTH, height: int = HEIGHT):
        self.width, self.height = int(width), int(height)
        _, _, w, h = VIDEO
        mask = Image.new("L", (w * 2, h * 2))
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), 32, fill=255)
        self._mask = mask.resize((w, h), _RESAMPLE.LANCZOS)
        # The middle of a video frame is fully opaque. Blend only its rounded corners.
        self._corners = []
        for x in (0, w - 20):
            for y in (0, h - 20):
                corner = self._mask.crop((x, y, x + 20, y + 20)).point(lambda v: 255 - v)
                self._corners.append(((VIDEO[0] + x, VIDEO[1] + y), corner))
        self._layout_key = self._layout = None

    @staticmethod
    def touch_buttons(mirror=False):
        # Only visible after a tap. Never cover the instruction, mic or clock.
        if mirror:
            return {"camera": (40, 245, 188, 295), "mirror": (204, 245, 354, 295),
                    "exit": (370, 245, 518, 295)}
        return {"camera": (103, 245, 267, 295), "exit": (291, 245, 455, 295)}

    def hit_test(self, x: int, y: int, *, mirror=False) -> str | None:
        x, y = x * WIDTH / self.width, y * HEIGHT / self.height
        for name, (x1, y1, x2, y2) in self.touch_buttons(mirror).items():
            if x1 <= x <= x2 and y1 <= y <= y2:
                return name
        return None

    def _background(self, state, placeholder):
        if state.phase == "speaking":
            icon = "speaker"
        else:
            icon = "mic" if state.microphone else "muted"
        label = state.mode_label if state.connected or state.demo_mode != "live" else "离线"
        key = (state.date_str, state.clock_hm, state.wifi, state.message, label, icon, placeholder)
        if self._layout_key == key:
            return self._layout.copy()
        base = Image.new("RGB", (WIDTH, HEIGHT), _BG)
        d = ImageDraw.Draw(base)
        if placeholder:
            x, y, w, h = VIDEO
            base.paste((8, 26, 42), (x, y, x + w, y + h), self._mask)
            _line(d, placeholder, x + w // 2, y + h // 2, 19, color=_MUTED, center=True)
        today = date.fromisoformat(state.date_str)
        link = "unknown" if state.wifi is None else "wifi" if state.wifi else "offline"
        base.paste(_icon(link), (579, 99))
        _line(d, state.clock_hm, 589, 139, 21, center=True, width=82)
        _line(d, f"{today.month}月{today.day}日", 589, 162, 11, color=_MUTED, center=True, width=82)
        _line(d, "星期" + "一二三四五六日"[today.weekday()], 589, 179, 11,
              color=_MUTED, center=True, width=82)
        d.line((202, 349, 202, 439), (26, 65, 80))
        left = 108 - (28 + 16 * len(label)) // 2
        base.paste(_icon(icon), (left, 414))
        _line(d, label, left + 28, 424, 16, width=70)
        _line(d, state.message.title, 252, 371, 30, bold=True)
        _line(d, state.message.detail, 252, 411, 19, color=_MUTED)
        self._layout, self._layout_key = base, key
        return base.copy()

    def render(self, state: UIFrameState, *, show_controls=False, camera_view=False,
               camera_frame=None, paused=False, failed=False, mirror_enabled=False,
               mirror_pin=None, paired=False):
        placeholder = None
        if not camera_view:
            placeholder = "画面已隐藏"
        elif failed:
            placeholder = "相机暂不可用"
        elif paused:
            placeholder = "预览已暂停"
        elif camera_frame is None:
            placeholder = "正在连接相机…"
        out = self._background(state, placeholder)
        d = ImageDraw.Draw(out)
        if not placeholder:
            x, y, w, h = VIDEO
            video = camera_frame
            if video.size != (w, h):
                video = video.resize((w, h), _RESAMPLE.BILINEAR)
            out.paste(video, (x, y))
            for (left, top), mask in self._corners:
                out.paste(_BG, (left, top, left + 20, top + 20), mask)
            # Leave the original clock and FPS overlays unobstructed.
            d.ellipse((26, 42, 35, 51), fill=(35, 244, 142))
        out.paste(_portrait(state.eyes, state.phase == "listening"), (48, 336))
        if state.phase in ("listening", "speaking") and not state.message.detail:
            _wave(d, state)
        if paired:
            _line(d, "推流已授权", 589, 216, 12, color=_MINT, center=True, width=80)
        if mirror_pin is not None:
            d.rounded_rectangle((81, 72, 477, 259), 20, fill=(9, 32, 46), outline=_MINT, width=2)
            _line(d, "在平板上输入连接码", 279, 108, 21, center=True)
            _line(d, mirror_pin[:3] + "  " + mirror_pin[3:], 279, 164, 52, color=_MINT, center=True)
            _line(d, "两分钟内有效 · 轻点取消", 279, 224, 17, color=_MUTED, center=True)
        elif show_controls:
            titles = {"camera": "隐藏画面" if camera_view else "显示画面", "exit": "返回桌面",
                      "mirror": "停止推流" if paired else "平板预览"}
            for action, box in self.touch_buttons(mirror_enabled).items():
                d.rounded_rectangle(box, 15, fill=(9, 32, 46), outline=(70, 119, 132))
                _line(d, titles[action], (box[0] + box[2]) // 2, 270, 18, center=True)
        if out.size != (self.width, self.height):
            out = out.resize((self.width, self.height), _RESAMPLE.BILINEAR)
        return out
