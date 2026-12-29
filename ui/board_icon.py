"""Build the launcher glyph from the board UI palette at its native pixel size.

Run only when packaging or installing the icon. No bitmaps, fonts or services
are needed to generate the artwork. The live display never imports this module.
"""

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from ui.board_renderer import _BG, _MINT, _RESAMPLE


def launcher_icon(size=128):
    if type(size) is not int or not 32 <= size <= 512:
        raise ValueError("expected a square launcher icon from 32 to 512 pixels")

    # Use a fixed 512-unit grid for the whole family, downsample once at export.
    tile = Image.new("RGB", (512, 512), _BG)
    d = ImageDraw.Draw(tile)
    for y in range(512):
        lift = (1 - y / 511) ** 1.4
        d.line((0, y, 511, y), (4 + int(9 * lift), 19 + int(33 * lift), 36 + int(36 * lift)))
    d.rounded_rectangle((4, 4, 507, 507), 117, outline=(29, 82, 98), width=5)

    # A rounded doorway and the same two pill eyes and small smile as the panel.
    arch = Image.new("L", tile.size)
    a = ImageDraw.Draw(arch)
    a.arc((100, 62, 412, 374), 180, 360, fill=255, width=31)
    a.line((115, 217, 115, 379), fill=255, width=31)
    a.line((397, 218, 397, 266), fill=255, width=31)
    a.arc((100, 327, 204, 431), 90, 180, fill=255, width=31)
    a.line((152, 416, 360, 416), fill=255, width=31)
    a.arc((308, 327, 412, 431), 0, 90, fill=255, width=31)
    a.line((397, 380, 397, 376), fill=255, width=31)
    for x, y in ((397, 266), (397, 376)):
        a.ellipse((x - 15, y - 15, x + 15, y + 15), fill=255)

    face = Image.new("L", tile.size)
    f = ImageDraw.Draw(face)
    for x in (205, 307):
        f.rounded_rectangle((x - 21, 187, x + 21, 274), 21, fill=255)
    f.arc((204, 248, 308, 339), 35, 145, fill=255, width=17)
    for x in (220, 292):
        f.ellipse((x - 8, 307, x + 8, 323), fill=255)

    glow = ImageChops.lighter(arch, face).filter(ImageFilter.GaussianBlur(19))
    tile.paste((8, 114, 126), mask=glow)
    gradient = Image.new("RGB", tile.size)
    g = ImageDraw.Draw(gradient)
    for y in range(512):
        t = max(0.0, min(1.0, (y - 62) / 369))
        g.line((0, y, 511, y), (int(112 - 95 * t), int(254 - 53 * t), int(216 - 5 * t)))
    tile.paste(gradient, mask=arch)
    tile.paste(_MINT, mask=face)
    for x in (205, 307):
        d.line((x - 9, 207, x, 199), (183, 255, 242), width=6)
    d.ellipse((374, 298, 420, 344), fill=(255, 190, 97))

    alpha = Image.new("L", tile.size)
    ImageDraw.Draw(alpha).rounded_rectangle((4, 4, 507, 507), 117, fill=255)
    tile.putalpha(alpha)
    return tile.resize((size, size), _RESAMPLE.LANCZOS)
