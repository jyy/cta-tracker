"""Local window emulator for hzeller/rpi-rgb-led-matrix.

Provides drop-in replacements for ``RGBMatrix``, ``RGBMatrixOptions``, and
``graphics`` (``Color``, ``Font``, ``DrawLine``, ``DrawText``, ``DrawCircle``)
so ``cta_tracker.py`` can be previewed locally in a desktop window without
Raspberry Pi GPIO hardware or third-party GUI packages.

Window backends:
- macOS: Native Cocoa/AppKit + CoreGraphics window via ``ctypes`` (zero pip deps)
- Linux/Windows/other: ``tkinter`` (Tk >= 8.6) ``PhotoImage`` backend
- Headless: Pure-Python PNG frame export for testing/screenshots
"""

import ctypes
import ctypes.util
import math
import os
import struct
import sys
import zlib

DEFAULT_FONT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "6x10.bdf")

# Global optional key press callback: fn(key_str) -> None
_key_handler = None
_window_subtitle = ""


def set_key_handler(handler):
    """Register a callback ``handler(key: str)`` for emulator window key presses."""
    global _key_handler
    _key_handler = handler


def set_window_subtitle(subtitle):
    """Update dynamic status text appended to the emulator window title."""
    global _window_subtitle
    _window_subtitle = subtitle


class RGBMatrixOptions:
    """Drop-in configuration object matching ``rgbmatrix.RGBMatrixOptions``."""

    def __init__(self):
        self.rows = 32
        self.cols = 32
        self.chain_length = 1
        self.parallel = 1
        self.hardware_mapping = "regular"
        self.gpio_slowdown = 1
        self.brightness = 100
        self.pixel_mapper_config = ""
        self.drop_privileges = True
        self.drop_priv_user = "daemon"
        self.drop_priv_group = "daemon"
        # Emulator-specific extensions
        self.emulator_scale = int(os.environ.get("CTA_EMULATOR_SCALE", "15"))
        self.emulator_1to1 = False
        self.emulator_pitch_mm = 4.0
        self.emulator_title = "CTA Bus Tracker — 32×32 LED Matrix"
        self.emulator_headless = os.environ.get("CTA_EMULATOR_BACKEND", "").lower() == "headless"


class _Color:
    """Drop-in replacement for ``rgbmatrix.graphics.Color``."""

    __slots__ = ("red", "green", "blue")

    def __init__(self, r=0, g=0, b=0):
        self.red = max(0, min(255, int(r)))
        self.green = max(0, min(255, int(g)))
        self.blue = max(0, min(255, int(b)))


class _Glyph:
    __slots__ = ("dwidth_x", "bbx_w", "bbx_h", "bbx_xoff", "bbx_yoff", "rows")

    def __init__(self, dwidth_x, bbx_w, bbx_h, bbx_xoff, bbx_yoff, rows):
        self.dwidth_x = dwidth_x
        self.bbx_w = bbx_w
        self.bbx_h = bbx_h
        self.bbx_xoff = bbx_xoff
        self.bbx_yoff = bbx_yoff
        self.rows = rows  # tuple of ints (MSB-aligned to bbx_w bits)


class _Font:
    """BDF bitmap font loader matching ``rgbmatrix.graphics.Font``."""

    def __init__(self):
        self.glyphs = {}
        self.default_glyph = None
        self.height = 10
        self.baseline = 8

    def LoadFont(self, path):
        resolved = path
        if not os.path.exists(resolved):
            # Fall back to bundled repo font of the same basename (e.g., fonts/6x10.bdf)
            candidate = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "fonts",
                os.path.basename(path),
            )
            if os.path.exists(candidate):
                resolved = candidate
            elif os.path.exists(DEFAULT_FONT_PATH):
                resolved = DEFAULT_FONT_PATH
            else:
                raise FileNotFoundError(f"BDF font not found: {path}")

        glyphs = {}
        ascent = 8
        descent = 2

        encoding = None
        dwidth_x = 6
        bbx = (6, 10, 0, -2)
        in_bitmap = False
        bitmap_rows = []

        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line:
                    continue
                if in_bitmap:
                    if line == "ENDCHAR":
                        in_bitmap = False
                        w, h, xoff, yoff = bbx
                        byte_width = max(1, (w + 7) // 8)
                        total_bits = byte_width * 8
                        parsed_rows = []
                        for hex_str in bitmap_rows[:h]:
                            val = int(hex_str[: byte_width * 2], 16)
                            # Shift so bit (w - 1) is the leftmost pixel of BBX
                            parsed_rows.append(val >> (total_bits - w))
                        while len(parsed_rows) < h:
                            parsed_rows.append(0)
                        glyph = _Glyph(dwidth_x, w, h, xoff, yoff, tuple(parsed_rows))
                        if encoding is not None and encoding >= 0:
                            glyphs[encoding] = glyph
                    else:
                        bitmap_rows.append(line)
                    continue

                parts = line.split()
                cmd = parts[0]
                if cmd == "STARTCHAR":
                    encoding = None
                    bitmap_rows = []
                elif cmd == "ENCODING" and len(parts) >= 2:
                    encoding = int(parts[1])
                elif cmd == "DWIDTH" and len(parts) >= 2:
                    dwidth_x = int(parts[1])
                elif cmd == "BBX" and len(parts) >= 5:
                    bbx = (int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4]))
                elif cmd == "FONT_ASCENT" and len(parts) >= 2:
                    ascent = int(parts[1])
                elif cmd == "FONT_DESCENT" and len(parts) >= 2:
                    descent = int(parts[1])
                elif cmd == "BITMAP":
                    in_bitmap = True
                    bitmap_rows = []

        self.glyphs = glyphs
        self.height = ascent + descent
        self.baseline = ascent
        self.default_glyph = glyphs.get(ord("?")) or next(iter(glyphs.values()), None)
        return True

    def CharacterWidth(self, char_code):
        glyph = self.glyphs.get(char_code, self.default_glyph)
        return glyph.dwidth_x if glyph else 0


class _GraphicsNamespace:
    """Drop-in replacement for ``rgbmatrix.graphics`` module."""

    Color = _Color
    Font = _Font

    @staticmethod
    def DrawLine(canvas, x0, y0, x1, y1, color):
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        r, g, b = color.red, color.green, color.blue
        dx = abs(x1 - x0)
        sx = 1 if x0 < x1 else -1
        dy = -abs(y1 - y0)
        sy = 1 if y0 < y1 else -1
        err = dx + dy

        while True:
            canvas.SetPixel(x0, y0, r, g, b)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    @staticmethod
    def DrawCircle(canvas, x0, y0, radius, color):
        x0, y0, radius = int(x0), int(y0), int(radius)
        r, g, b = color.red, color.green, color.blue
        x = radius
        y = 0
        err = 1 - x
        while x >= y:
            for px, py in (
                (x0 + x, y0 + y), (x0 + y, y0 + x),
                (x0 - y, y0 + x), (x0 - x, y0 + y),
                (x0 - x, y0 - y), (x0 - y, y0 - x),
                (x0 + y, y0 - x), (x0 + x, y0 - y),
            ):
                canvas.SetPixel(px, py, r, g, b)
            y += 1
            if err < 0:
                err += 2 * y + 1
            else:
                x -= 1
                err += 2 * (y - x + 1)

    @staticmethod
    def DrawText(canvas, font, x, y, color, text, backgroundColor=None, kerningOffset=0):
        x = int(x)
        y = int(y)
        start_x = x
        r, g, b = color.red, color.green, color.blue

        for ch in str(text):
            glyph = font.glyphs.get(ord(ch), font.default_glyph)
            if glyph is None:
                continue

            # Match hzeller/rpi-rgb-led-matrix lib/bdf-font.cc: y_pos = y - g->height - g->y_offset
            top_y = y - glyph.bbx_yoff - glyph.bbx_h
            left_x = x + glyph.bbx_xoff
            w = glyph.bbx_w

            for row_idx, row_bits in enumerate(glyph.rows):
                py = top_y + row_idx
                if backgroundColor is None and row_bits == 0:
                    continue
                for col_idx in range(w):
                    bit_on = (row_bits >> (w - 1 - col_idx)) & 1
                    if bit_on:
                        canvas.SetPixel(left_x + col_idx, py, r, g, b)
                    elif backgroundColor is not None:
                        canvas.SetPixel(
                            left_x + col_idx,
                            py,
                            backgroundColor.red,
                            backgroundColor.green,
                            backgroundColor.blue,
                        )

            x += glyph.dwidth_x + kerningOffset

        return x - start_x


graphics = _GraphicsNamespace()


class FrameCanvas:
    """Offscreen logical LED canvas matching ``rgbmatrix.FrameCanvas``."""

    def __init__(self, width, height):
        self.width = width
        self.height = height
        self._pixels = [(0, 0, 0)] * (width * height)

    def Clear(self):
        self._pixels = [(0, 0, 0)] * (self.width * self.height)

    def Fill(self, r, g, b):
        c = (max(0, min(255, int(r))), max(0, min(255, int(g))), max(0, min(255, int(b))))
        self._pixels = [c] * (self.width * self.height)

    def SetPixel(self, x, y, r, g, b):
        x, y = int(x), int(y)
        if 0 <= x < self.width and 0 <= y < self.height:
            self._pixels[y * self.width + x] = (
                max(0, min(255, int(r))),
                max(0, min(255, int(g))),
                max(0, min(255, int(b))),
            )

    def SetImage(self, image, offset_x=0, offset_y=0):
        rgb_img = image.convert("RGB")
        iw, ih = rgb_img.size
        for iy in range(ih):
            for ix in range(iw):
                r, g, b = rgb_img.getpixel((ix, iy))
                self.SetPixel(offset_x + ix, offset_y + iy, r, g, b)


class _LEDMatrixRenderer:
    """Renders a logical W×H LED grid into an RGBA image buffer with radial LED emission."""

    PCB_BG = (7, 7, 9)
    BEZEL_BORDER = (26, 26, 32)
    UNLIT_DIODE = (16, 16, 20)

    def __init__(self, cols, rows, cell_size=15, brightness=75):
        self.cols = cols
        self.rows = rows
        self.cell_size = max(6, int(cell_size))
        self.brightness = max(5, min(100, int(brightness)))
        # Wide 360-degree radial PSF (extends ~1.1 cells past center) for realistic
        # optical LED bloom + close-set round diodes. Keep bezel >= stamp_pad + 4
        # so edge pixels (x=0, y=0, x=31, y=31) never clip or overflow buffer bounds.
        self._stamp_pad = max(4, int(math.ceil(self.cell_size * 0.60)))
        self._stamp_size = self.cell_size + 2 * self._stamp_pad
        self.bezel = max(12, self._stamp_pad + 4)

        self.img_w = self.cols * self.cell_size + 2 * self.bezel
        self.img_h = self.rows * self.cell_size + 2 * self.bezel

        self._stamp_geometry = self._precompute_stamp_geometry(self.cell_size, self._stamp_size)
        self._stamp_cache = {}
        self._base_buffer = self._build_base_buffer()

    @staticmethod
    def _precompute_stamp_geometry(cs, stamp_size):
        """Precompute a crisp round LED lens (sharp AA rim) + separate subtle bloom halo."""
        center = (stamp_size - 1) / 2.0
        half_pitch = cs / 2.0
        # 0.82 = large, closely spaced round dots; aa = tight ~1.5px anti-aliased rim (no blur!)
        r_core = 0.82
        aa = max(0.04, 2.2 / cs)

        rows_geom = []
        for py in range(stamp_size):
            row = []
            for px in range(stamp_size):
                d = math.hypot(px - center, py - center) / half_pitch
                if d > 2.15:
                    row.append((0.0, 0.0))
                    continue

                # Crisp circular diode silhouette (sharp 1-2px AA edge, never blurry)
                if d <= r_core - aa:
                    lens = 1.0
                elif d < r_core + aa:
                    t = (r_core + aa - d) / (2.0 * aa)
                    lens = t * t * (3.0 - 2.0 * t)
                else:
                    lens = 0.0

                # Gentle dome luminance inside the crisp rim + center die highlight
                dome = 1.0 - 0.16 * min(1.0, (d / r_core) ** 2)
                core = lens * dome * 0.92
                hotspot = lens * max(0.0, 1.0 - (d / 0.52) ** 2) * 0.22

                # Separate low-intensity wide optical bloom (radiates light without blurring rim)
                bloom = 0.095 * math.exp(-1.25 * (d * d)) * ((1.0 - min(1.0, d / 2.15)) ** 1.5)

                row.append((min(1.0, core + bloom), hotspot))
            rows_geom.append(row)
        return rows_geom

    def _build_base_buffer(self):
        """Build static RGBA background with subtle unlit LED dots and bezel outline."""
        w, h = self.img_w, self.img_h
        cs = self.cell_size
        bg_r, bg_g, bg_b = self.PCB_BG
        unlit_r, unlit_g, unlit_b = self.UNLIT_DIODE

        bg_px = bytes((bg_r, bg_g, bg_b, 255))
        buf = bytearray(bg_px * (w * h))

        # Prebuild one subtle circular unlit cavity tile matching the 0.82 core radius
        center = (cs - 1) / 2.0
        half_pitch = cs / 2.0
        aa = max(0.04, 2.2 / cs)
        unlit_rows = []
        for py in range(cs):
            b_row = bytearray()
            for px in range(cs):
                d = math.hypot(px - center, py - center) / half_pitch
                if d <= 0.82 - aa:
                    lens = 1.0
                elif d < 0.82 + aa:
                    t = (0.82 + aa - d) / (2.0 * aa)
                    lens = t * t * (3.0 - 2.0 * t)
                else:
                    lens = 0.0
                pr = int(bg_r + (unlit_r - bg_r) * lens)
                pg = int(bg_g + (unlit_g - bg_g) * lens)
                pb = int(bg_b + (unlit_b - bg_b) * lens)
                b_row.extend((pr, pg, pb, 255))
            unlit_rows.append(bytes(b_row))

        stride = w * 4
        cell_bytes = cs * 4
        for row in range(self.rows):
            base_y = self.bezel + row * cs
            for col in range(self.cols):
                row_off = base_y * stride + (self.bezel + col * cs) * 4
                for u_row in unlit_rows:
                    buf[row_off : row_off + cell_bytes] = u_row
                    row_off += stride

        # Subtle 1px border around the active LED panel perimeter
        x0 = self.bezel - 2
        y0 = self.bezel - 2
        x1 = self.bezel + self.cols * cs + 1
        y1 = self.bezel + self.rows * cs + 1
        border_px = bytes((*self.BEZEL_BORDER, 255))

        if 0 <= y0 < h and 0 <= y1 < h:
            row_bytes = border_px * (x1 - x0 + 1)
            buf[(y0 * w + x0) * 4 : (y0 * w + x1 + 1) * 4] = row_bytes
            buf[(y1 * w + x0) * 4 : (y1 * w + x1 + 1) * 4] = row_bytes
            for y in range(y0 + 1, y1):
                buf[(y * w + x0) * 4 : (y * w + x0 + 1) * 4] = border_px
                buf[(y * w + x1) * 4 : (y * w + x1 + 1) * 4] = border_px

        return buf

    def _get_lit_stamp(self, rgb):
        """Return precomputed list of (py, px_offset_bytes, r, g, b) spans for a lit RGB color."""
        stamp = self._stamp_cache.get(rgb)
        if stamp is not None:
            return stamp

        r, g, b = rgb
        b_scale = 0.15 + 0.85 * (self.brightness / 100.0)
        er = ((r / 255.0) ** 0.76) * 255.0 * b_scale
        eg = ((g / 255.0) ** 0.76) * 255.0 * b_scale
        eb = ((b / 255.0) ** 0.76) * 255.0 * b_scale
        peak = max(er, eg, eb)

        # Store active pixels per stamp row for fast additive emission blending
        stamp_rows = []
        for py, geom_row in enumerate(self._stamp_geometry):
            active_pixels = []
            for px, (intensity, hotspot) in enumerate(geom_row):
                if intensity <= 0.004:
                    continue
                whiten = hotspot * (peak / 255.0) * 65.0
                sr = min(255, int(er * intensity + whiten))
                sg = min(255, int(eg * intensity + whiten))
                sb = min(255, int(eb * intensity + whiten))
                if sr > 0 or sg > 0 or sb > 0:
                    active_pixels.append((px * 4, sr, sg, sb))
            if active_pixels:
                stamp_rows.append((py, active_pixels))

        self._stamp_cache[rgb] = stamp_rows
        return stamp_rows

    def render_rgba(self, pixels):
        """Render W×H pixel list by stamping overlapping radial LED light fields."""
        buf = bytearray(self._base_buffer)
        cs = self.cell_size
        stride = self.img_w * 4
        bezel_minus_pad = self.bezel - self._stamp_pad
        get_stamp = self._get_lit_stamp

        idx = 0
        for row in range(self.rows):
            top_y = bezel_minus_pad + row * cs
            for col in range(self.cols):
                rgb = pixels[idx]
                idx += 1
                if rgb == (0, 0, 0):
                    continue
                left_byte = (bezel_minus_pad + col * cs) * 4
                for py, active_pixels in get_stamp(rgb):
                    row_base = (top_y + py) * stride + left_byte
                    for x_off, sr, sg, sb in active_pixels:
                        p = row_base + x_off
                        # Additive light emission above dark cavity floor
                        nr = buf[p] + sr
                        ng = buf[p + 1] + sg
                        nb = buf[p + 2] + sb
                        buf[p] = 255 if nr > 255 else nr
                        buf[p + 1] = 255 if ng > 255 else ng
                        buf[p + 2] = 255 if nb > 255 else nb
        return buf

    def encode_png(self, rgba_buf):
        """Encode RGBA buffer as standard PNG bytes using stdlib ``zlib``."""
        w, h = self.img_w, self.img_h
        raw = bytearray()
        row_stride = w * 4
        for y in range(h):
            raw.append(0)  # Filter type 0 (None)
            raw.extend(rgba_buf[y * row_stride : (y + 1) * row_stride])

        def chunk(tag, data):
            crc = zlib.crc32(tag + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), level=6))
            + chunk(b"IEND", b"")
        )


class _NSPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _NSSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _NSRect(ctypes.Structure):
    _fields_ = [("origin", _NSPoint), ("size", _NSSize)]


def _NSRect_make(x, y, w, h):
    return _NSRect(_NSPoint(x, y), _NSSize(w, h))


def _macos_backing_scale():
    """Return Retina backingScaleFactor (e.g. 2.0) of the main macOS screen."""
    if sys.platform != "darwin":
        return 1.0
    try:
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p

        msg_ptr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_dbl = ctypes.CFUNCTYPE(ctypes.c_double, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

        screen = msg_ptr(objc.objc_getClass(b"NSScreen"), objc.sel_registerName(b"mainScreen"))
        if screen:
            scale = msg_dbl(screen, objc.sel_registerName(b"backingScaleFactor"))
            if scale >= 1.0:
                return float(scale)
    except Exception:
        pass
    return 2.0 if sys.platform == "darwin" else 1.0


def _macos_points_per_mm():
    """Return logical macOS screen points per physical millimeter via CoreGraphics EDID."""
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.argtypes = []
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayScreenSize.argtypes = [ctypes.c_uint32]
        cg.CGDisplayScreenSize.restype = _NSSize
        cg.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
        cg.CGDisplayPixelsWide.restype = ctypes.c_size_t

        did = cg.CGMainDisplayID()
        mm = cg.CGDisplayScreenSize(did)
        pw = cg.CGDisplayPixelsWide(did)
        if mm.width > 10.0 and pw > 0:
            return float(pw) / float(mm.width)
    except Exception:
        pass
    return None


class _CocoaWindowBackend:
    """Zero-dependency native macOS NSWindow backend using ctypes + AppKit/CoreGraphics."""

    def __init__(self, width, height, title, win_width_pt=None, win_height_pt=None):
        self.width = width
        self.height = height
        self.win_width_pt = float(win_width_pt if win_width_pt is not None else width)
        self.win_height_pt = float(win_height_pt if win_height_pt is not None else height)
        self.base_title = title
        self._last_title = None
        self._active_rgba = None  # Retain buffer backing current CGImage

        self.objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        self.appkit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        self.cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self.qc = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/QuartzCore.framework/QuartzCore")

        self.objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self.objc.objc_getClass.restype = ctypes.c_void_p
        self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self.objc.sel_registerName.restype = ctypes.c_void_p

        self._send_cache = {}
        self._setup_cg()
        self._setup_window()

    def _sel(self, name):
        return self.objc.sel_registerName(name.encode("ascii"))

    def _cls(self, name):
        return self.objc.objc_getClass(name.encode("ascii"))

    def _msg(self, restype, *argtypes):
        sig = (restype, argtypes)
        fn = self._send_cache.get(sig)
        if fn is None:
            proto = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)
            fn = proto(("objc_msgSend", self.objc))
            self._send_cache[sig] = fn
        return fn

    def _nsstring(self, text):
        fn = self._msg(ctypes.c_void_p, ctypes.c_char_p)
        return fn(self._cls("NSString"), self._sel("stringWithUTF8String:"), text.encode("utf-8"))

    def _setup_cg(self):
        self.cg.CGColorSpaceCreateDeviceRGB.argtypes = []
        self.cg.CGColorSpaceCreateDeviceRGB.restype = ctypes.c_void_p

        self.cg.CGDataProviderCreateWithData.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        self.cg.CGDataProviderCreateWithData.restype = ctypes.c_void_p

        self.cg.CGImageCreate.argtypes = [
            ctypes.c_size_t,
            ctypes.c_size_t,
            ctypes.c_size_t,
            ctypes.c_size_t,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_bool,
            ctypes.c_int32,
        ]
        self.cg.CGImageCreate.restype = ctypes.c_void_p
        self.cg.CGImageRelease.argtypes = [ctypes.c_void_p]
        self.cg.CGImageRelease.restype = None
        self.cg.CGDataProviderRelease.argtypes = [ctypes.c_void_p]
        self.cg.CGDataProviderRelease.restype = None
        self.cg.CGColorCreateGenericRGB.argtypes = [
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
        ]
        self.cg.CGColorCreateGenericRGB.restype = ctypes.c_void_p

        self.color_space = self.cg.CGColorSpaceCreateDeviceRGB()

    def _setup_window(self):
        msg_ptr = self._msg(ctypes.c_void_p)
        msg_void_bool = self._msg(None, ctypes.c_bool)
        msg_void_ptr = self._msg(None, ctypes.c_void_p)
        msg_bool_int = self._msg(ctypes.c_bool, ctypes.c_long)

        # Initialize NSApplication as a foreground desktop window app
        self.ns_app = msg_ptr(self._cls("NSApplication"), self._sel("sharedApplication"))
        msg_bool_int(self.ns_app, self._sel("setActivationPolicy:"), 0)  # Regular app
        self._msg(None)(self.ns_app, self._sel("finishLaunching"))

        # Style mask: Titled (1) | Closable (2) | Miniaturizable (4) | Resizable (8) = 15
        rect = _NSRect_make(200.0, 200.0, self.win_width_pt, self.win_height_pt)
        win_alloc = msg_ptr(self._cls("NSWindow"), self._sel("alloc"))
        init_win = self._msg(
            ctypes.c_void_p,
            _NSRect,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_bool,
        )
        self.window = init_win(
            win_alloc,
            self._sel("initWithContentRect:styleMask:backing:defer:"),
            rect,
            15,
            2,  # NSBackingStoreBuffered
            False,
        )
        msg_void_bool(self.window, self._sel("setReleasedWhenClosed:"), False)

        # Keep square aspect ratio when resizing
        aspect = _NSSize(self.win_width_pt, self.win_height_pt)
        self._msg(None, _NSSize)(self.window, self._sel("setContentAspectRatio:"), aspect)

        # Dark matte window background
        ns_color = self._msg(
            ctypes.c_void_p,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
        )(
            self._cls("NSColor"),
            self._sel("colorWithSRGBRed:green:blue:alpha:"),
            8.0 / 255.0,
            8.0 / 255.0,
            10.0 / 255.0,
            1.0,
        )
        msg_void_ptr(self.window, self._sel("setBackgroundColor:"), ns_color)

        # Layer-backed contentView for direct GPU CGImage presentation
        self.content_view = msg_ptr(self.window, self._sel("contentView"))
        msg_void_bool(self.content_view, self._sel("setWantsLayer:"), True)
        self.layer = msg_ptr(self.content_view, self._sel("layer"))
        msg_void_ptr(self.layer, self._sel("setContentsGravity:"), self._nsstring("resizeAspect"))
        bg_cg = self.cg.CGColorCreateGenericRGB(8.0 / 255.0, 8.0 / 255.0, 10.0 / 255.0, 1.0)
        msg_void_ptr(self.layer, self._sel("setBackgroundColor:"), bg_cg)

        self.set_title(self.base_title)
        self._msg(None)(self.window, self._sel("center"))
        msg_void_ptr(self.window, self._sel("makeKeyAndOrderFront:"), None)
        msg_void_bool(self.ns_app, self._sel("activateIgnoringOtherApps:"), True)

        self._default_mode = self._nsstring("kCFRunLoopDefaultMode")
        self._distant_past = msg_ptr(self._cls("NSDate"), self._sel("distantPast"))

    def set_title(self, title):
        if title != self._last_title:
            self._last_title = title
            self._msg(None, ctypes.c_void_p)(self.window, self._sel("setTitle:"), self._nsstring(title))

    def pump_events(self):
        next_ev = self._msg(
            ctypes.c_void_p,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_bool,
        )
        send_ev = self._msg(None, ctypes.c_void_p)
        msg_ulong = self._msg(ctypes.c_ulong)
        msg_ushort = self._msg(ctypes.c_ushort)
        msg_ptr = self._msg(ctypes.c_void_p)
        msg_cstr = self._msg(ctypes.c_char_p)

        while True:
            ev = next_ev(
                self.ns_app,
                self._sel("nextEventMatchingMask:untilDate:inMode:dequeue:"),
                0xFFFFFFFFFFFFFFFF,
                self._distant_past,
                self._default_mode,
                True,
            )
            if not ev:
                break

            ev_type = msg_ulong(ev, self._sel("type"))
            if ev_type == 10:  # NSEventTypeKeyDown
                key_code = msg_ushort(ev, self._sel("keyCode"))
                flags = msg_ulong(ev, self._sel("modifierFlags"))
                ns_chars = msg_ptr(ev, self._sel("charactersIgnoringModifiers"))
                raw = msg_cstr(ns_chars, self._sel("UTF8String")) if ns_chars else b""
                ch = raw.decode("utf-8", errors="ignore") if raw else ""

                # Esc (keyCode 53), Q, or Cmd+Q exits cleanly
                if key_code == 53 or ch.lower() == "q" or ((flags & (1 << 20)) and ch.lower() == "q"):
                    raise KeyboardInterrupt
                if ch and _key_handler is not None:
                    _key_handler(ch)
                continue

            send_ev(self.ns_app, self._sel("sendEvent:"), ev)

        self._msg(None)(self.ns_app, self._sel("updateWindows"))

        is_visible = self._msg(ctypes.c_bool)(self.window, self._sel("isVisible"))
        if not is_visible:
            raise KeyboardInterrupt

    def present(self, rgba_buf):
        full_title = f"{self.base_title} — {_window_subtitle}" if _window_subtitle else self.base_title
        self.set_title(full_title)

        self.pump_events()

        if rgba_buf is not None:
            c_buf = (ctypes.c_ubyte * len(rgba_buf)).from_buffer(rgba_buf)
            provider = self.cg.CGDataProviderCreateWithData(
                None,
                ctypes.cast(c_buf, ctypes.c_void_p),
                len(rgba_buf),
                None,
            )
            # kCGImageAlphaNoneSkipLast (5) | kCGBitmapByteOrder32Big (1 << 14 = 16384) = 16389
            cg_img = self.cg.CGImageCreate(
                self.width,
                self.height,
                8,
                32,
                self.width * 4,
                self.color_space,
                16389,
                provider,
                None,
                True,
                0,
            )
            self._msg(None, ctypes.c_void_p)(self.layer, self._sel("setContents:"), cg_img)
            self.cg.CGImageRelease(cg_img)
            self.cg.CGDataProviderRelease(provider)
            self._active_rgba = (rgba_buf, c_buf)

    def close(self):
        if getattr(self, "window", None):
            self._msg(None)(self.window, self._sel("close"))
            self.window = None


class _TkWindowBackend:
    """Cross-platform Tkinter window fallback (requires Tk >= 8.6)."""

    def __init__(self, width, height, title):
        import tkinter as tk

        self.tk = tk
        self.width = width
        self.height = height
        self.base_title = title
        self._closed = False

        self.root = tk.Tk()
        self.root.title(title)
        self.root.configure(bg="#08080a")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Key>", self._on_key)

        self.canvas = tk.Canvas(
            self.root,
            width=width,
            height=height,
            bg="#08080a",
            highlightthickness=0,
        )
        self.canvas.pack()
        self._photo = None
        self._img_id = None

    def _on_close(self):
        self._closed = True

    def _on_key(self, event):
        if event.keysym == "Escape" or (event.char and event.char.lower() == "q"):
            self._closed = True
            return
        if event.char and _key_handler is not None:
            _key_handler(event.char)

    def present(self, rgba_buf):
        if self._closed:
            raise KeyboardInterrupt

        full_title = f"{self.base_title} — {_window_subtitle}" if _window_subtitle else self.base_title
        self.root.title(full_title)

        if rgba_buf is not None:
            # Convert RGBA to binary P6 PPM for zero-dependency Tk 8.6 PhotoImage
            rgb = bytearray((len(rgba_buf) // 4) * 3)
            rgb[0::3] = rgba_buf[0::4]
            rgb[1::3] = rgba_buf[1::4]
            rgb[2::3] = rgba_buf[2::4]
            header = f"P6\n{self.width} {self.height}\n255\n".encode("ascii")
            self._photo = self.tk.PhotoImage(data=header + bytes(rgb))
            if self._img_id is None:
                self._img_id = self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
            else:
                self.canvas.itemconfig(self._img_id, image=self._photo)

        self.root.update_idletasks()
        self.root.update()
        if self._closed:
            raise KeyboardInterrupt

    def close(self):
        if self.root is not None:
            try:
                self.root.destroy()
            except Exception:
                pass
            self.root = None


class RGBMatrix:
    """Drop-in local emulator matching ``rgbmatrix.RGBMatrix``."""

    def __init__(self, options=None):
        self.options = options or RGBMatrixOptions()
        self.width = self.options.cols * self.options.chain_length
        self.height = self.options.rows * self.options.parallel
        self._brightness = max(1, min(100, int(self.options.brightness)))

        headless = getattr(self.options, "emulator_headless", False)
        use_cocoa = (
            not headless
            and sys.platform == "darwin"
            and os.environ.get("CTA_EMULATOR_BACKEND", "").lower() != "tk"
        )

        scale_pt = getattr(self.options, "emulator_scale", 15)
        backing = _macos_backing_scale() if use_cocoa else 1.0

        if getattr(self.options, "emulator_1to1", False):
            pitch_mm = float(getattr(self.options, "emulator_pitch_mm", 4.0))
            pt_per_mm = _macos_points_per_mm() or (96.0 / 25.4)
            pitch_pt = pitch_mm * pt_per_mm
            cell_size = max(16, int(round(pitch_pt * max(1.0, backing))))
        else:
            # Render at native Retina pixel density (e.g. 2x) so LED rims are razor-sharp
            cell_size = max(8, int(round(scale_pt * backing)))

        self._renderer = _LEDMatrixRenderer(
            cols=self.width,
            rows=self.height,
            cell_size=cell_size,
            brightness=self._brightness,
        )

        if getattr(self.options, "emulator_1to1", False):
            pitch_mm = float(getattr(self.options, "emulator_pitch_mm", 4.0))
            pt_per_mm = _macos_points_per_mm() or (96.0 / 25.4)
            win_w_pt = (self._renderer.img_w / float(self._renderer.cell_size)) * pitch_mm * pt_per_mm
            win_h_pt = (self._renderer.img_h / float(self._renderer.cell_size)) * pitch_mm * pt_per_mm
        else:
            win_w_pt = self._renderer.img_w / backing
            win_h_pt = self._renderer.img_h / backing

        self._front_canvas = FrameCanvas(self.width, self.height)
        self._last_pixels = None
        self._last_rgba = None

        title = getattr(self.options, "emulator_title", "CTA Bus Tracker — 32×32 LED Matrix")

        if headless:
            self._window = None
        elif use_cocoa:
            self._window = _CocoaWindowBackend(
                self._renderer.img_w,
                self._renderer.img_h,
                title,
                win_width_pt=win_w_pt,
                win_height_pt=win_h_pt,
            )
        else:
            self._window = _TkWindowBackend(self._renderer.img_w, self._renderer.img_h, title)

    @property
    def brightness(self):
        return self._brightness

    @brightness.setter
    def brightness(self, value):
        clamped = max(1, min(100, int(value)))
        if clamped != self._brightness:
            self._brightness = clamped
            if hasattr(self, "_renderer"):
                self._renderer.brightness = clamped
                self._renderer._stamp_cache.clear()
            self._last_pixels = None

    def CreateFrameCanvas(self):
        return FrameCanvas(self.width, self.height)

    def SwapOnVSync(self, canvas):
        pixels_snapshot = tuple(canvas._pixels)
        changed = pixels_snapshot != self._last_pixels
        if changed:
            self._last_pixels = pixels_snapshot
            self._last_rgba = self._renderer.render_rgba(pixels_snapshot)

        if self._window is not None:
            self._window.present(self._last_rgba if changed else None)

        prev = self._front_canvas
        self._front_canvas = canvas
        return prev

    def save_screenshot(self, path):
        """Save the most recently swapped frame (or blank panel) as a PNG image."""
        rgba = self._last_rgba
        if rgba is None:
            rgba = self._renderer.render_rgba(self._front_canvas._pixels)
        png_bytes = self._renderer.encode_png(rgba)
        with open(path, "wb") as f:
            f.write(png_bytes)

    def Clear(self):
        self._front_canvas.Clear()
        if self._window is not None:
            self._window.close()
            self._window = None
