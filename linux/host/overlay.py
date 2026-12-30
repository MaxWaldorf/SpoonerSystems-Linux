# The game overlay on Linux: the C# GameOverlay (src/SpoonerSystems.cs).
#
# Invites, friend requests, beacons and refinery orders over the game, so you
# know to answer in the app: a see-through banner at the top of the screen Star
# Citizen is on, only while the game is the window in front. It never takes the
# focus and clicks go straight through it, so the game keeps the mouse and the
# keyboard.
#
# Windows: a layered WS_EX_TRANSPARENT | WS_EX_NOACTIVATE window drawn with GDI+.
# Here: a gtk-layer-shell surface on the overlay layer (above fullscreen
# windows), keyboard mode NONE and an empty input region, drawn with cairo and
# Pango. Wayland only; the X11 host has no overlay.
#
# The page drives it as on Windows:
#   overlay       { id, kind, title, name, what, place, secs }   show a note
#   overlay-done  { id }                                         it was answered
#   overlay-test  {}                                             a sample for 6 s, over any window
#   overlay-set   { on, size: s|m|l }                            Settings > ON-SCREEN NOTIFICATIONS
# SPOONER_OVERLAY_TEST=1 shows a sample over any window, over and over.
import ctypes
import ctypes.util
import glob
import math
import os
import time

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import GLib, Gdk, Gtk, GtkLayerShell, Pango, PangoCairo  # noqa: E402

SIZES = {"s": 0.8, "m": 1.0, "l": 1.3}  # as the C# SizeOf
FAMILY = "Barlow Semi Condensed"        # the page's own condensed face (app/app-fonts)
ANY_WINDOW = os.environ.get("SPOONER_OVERLAY_TEST") == "1"

# colours, as the C# Render
FILL = (9 / 255, 20 / 255, 27 / 255, 238 / 255)
HINT = (143 / 255, 190 / 255, 205 / 255)
WHITE = (246 / 255, 250 / 255, 252 / 255)
WHAT = (205 / 255, 225 / 255, 233 / 255)
AMBER = (255 / 255, 182 / 255, 63 / 255)
ACCENT = {
    "medical": (31, 157, 99), "fight": (208, 87, 63), "refinery": (69, 226, 155),
    "mining": (215, 154, 43), "rrr": (255, 216, 74),
}
CYAN = (43, 212, 240)


def load_fonts(app_dir):
    """Register the page's Barlow Semi Condensed with fontconfig, for this process only.

    Pango skips WOFF2 files (HarfBuzz can't read them compressed), so they are
    unpacked once to TTF in ~/.cache/spooner-systems/fonts with fontTools
    (python-fonttools + brotli). Without fontTools: a system font is used."""
    cache = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                         "spooner-systems", "fonts")
    ttfs = []
    for src in sorted(glob.glob(os.path.join(app_dir, "app-fonts", "BarlowSemiCondensed-*.woff2"))):
        dst = os.path.join(cache, os.path.basename(src)[:-len(".woff2")] + ".ttf")
        if not os.path.exists(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
            try:
                from fontTools.ttLib import TTFont
                os.makedirs(cache, exist_ok=True)
                font = TTFont(src)
                font.flavor = None
                font.save(dst + ".tmp")
                os.replace(dst + ".tmp", dst)
            except Exception:
                continue
        ttfs.append(dst)
    try:
        fc = ctypes.CDLL(ctypes.util.find_library("fontconfig") or "libfontconfig.so.1")
        fc.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        return sum(1 for f in ttfs if fc.FcConfigAppFontAddFile(None, f.encode()))
    except OSError:
        return 0


_fontmap = None


def fontmap():
    # its own font map, made after load_fonts: GTK's default one was made before
    # the page's fonts were registered and never sees them
    global _fontmap
    if _fontmap is None:
        _fontmap = PangoCairo.FontMap.new()
    return _fontmap


def spaced(t):
    # as the C# Spaced: upper case, a space between letters
    return " ".join((t or "").upper())


def cut(s, n):
    s = str(s or "").replace("\r", " ").replace("\n", " ").strip()
    return s[:n]


class GameOverlay:
    def __init__(self, game_in_front, game_monitor, log):
        """game_in_front() -> bool; game_monitor() -> Gdk.Monitor or None."""
        self.game_in_front = game_in_front
        self.game_monitor = game_monitor
        self.log = log
        self.On = True
        self.scale = 1.0
        self.id = self.kind = self.title = self.name = self.what = self.place = ""
        self.info = False
        self.start = self.until = 0.0
        self.testing = False
        self.alpha = 0.0
        self.drawn_alpha = -1.0
        self.game_seen = -1e9
        self.last_check = 0.0
        self.face = None          # the banner as last drawn: only redrawn when it changes
        self.drawn_for = None     # (monitor geometry, scale) the face was drawn for
        self.monitor = None       # the monitor the surface is on
        self.mon_now = None       # the game's monitor, as last looked up
        self.mon_checked = -1e9

        w = self.win = Gtk.Window()
        w.set_title("Spooner Systems overlay")
        w.set_app_paintable(True)
        vis = w.get_screen().get_rgba_visual()
        if vis is not None:
            w.set_visual(vis)
        GtkLayerShell.init_for_window(w)
        GtkLayerShell.set_namespace(w, "spooner-systems-overlay")
        GtkLayerShell.set_layer(w, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_anchor(w, GtkLayerShell.Edge.TOP, True)  # top middle
        GtkLayerShell.set_exclusive_zone(w, -1)
        GtkLayerShell.set_keyboard_mode(w, GtkLayerShell.KeyboardMode.NONE)
        w.connect("draw", self._draw)
        w.connect("realize", lambda *_: self._click_through())
        w.connect("map", lambda *_: self._click_through())
        if ANY_WINDOW:
            self._sample()
        GLib.timeout_add(50, self._step)

    # ---- what the page says --------------------------------------------------
    def show_note(self, m):
        try:
            secs = int(float(m.get("secs") or 0))
        except (TypeError, ValueError):
            secs = 0
        self.id = str(m.get("id") or "")
        self.kind = str(m.get("kind") or "")
        self.title = cut(m.get("title"), 40)
        self.info = self.kind in ("refinery", "rrr")  # nothing to answer
        self.name = cut(m.get("name"), 32)
        self.what = cut(m.get("what"), 80)
        self.place = cut(m.get("place"), 90)
        if not self.name and not self.what:
            self.what = cut(m.get("text"), 120)  # an older page
        self.start = time.monotonic()
        self.until = self.start + max(3, min(60, 20 if secs <= 0 else secs))
        self.testing = False
        self._forget()

    def done(self, which):
        if which and which == self.id:
            self.until = time.monotonic()

    def test(self):
        self.info = False
        self.id, self.kind, self.title = "test", "invite", "PARTY INVITE"
        self.name, self.what, self.place = "CitizenSpooner", "invites you to their party", ""
        self.start = time.monotonic()
        self.until = self.start + 6
        self.testing = True
        self._forget()

    def rescale(self, f):
        self.scale = f
        self._forget()

    def _sample(self):
        self.info = False
        self.id, self.kind, self.title = "test", "medical", "MEDICAL BEACON"
        self.name, self.what = "xX_AltFours_The_Longest_Xx", "needs medical assistance"
        self.place = "Stanton - ArcCorp Mining Area 141, near the Lyria orbital station"
        self.start = time.monotonic()
        self.until = self.start + 20
        self._forget()

    def _forget(self):
        self.drawn_for = None

    # ---- the window ----------------------------------------------------------
    def _click_through(self):
        gw = self.win.get_window()
        if gw is not None:
            gw.input_shape_combine_region(cairo.Region(), 0, 0)  # empty: every click goes to the game

    def _step(self):
        # as the C# Step: drawn once per note, fades in, sits still, fades out over
        # its last 3 s (the fade is the countdown); a brief miss of the game check
        # (alt-tab, a loading screen) doesn't hide it
        now = time.monotonic()
        if ANY_WINDOW and now > self.until + 4:
            self._sample()
        if self.testing and now >= self.until:
            self.testing = False
        live = self.On and self.id != "" and now < self.until
        if live and now - self.last_check > 0.25:  # xdotool, so not on every tick
            self.last_check = now
            if ANY_WINDOW or self.testing or self.game_in_front():
                self.game_seen = now
        show = live and now - self.game_seen < 0.7
        left = self.until - now
        target = min(1.0, max(0.0, left / 3.0)) if show else 0.0
        if target > self.alpha:
            self.alpha = min(target, self.alpha + 0.15)
        elif show:
            self.alpha = target
        else:
            self.alpha = max(0.0, self.alpha - 0.10)
        self.alpha = round(self.alpha * 64) / 64.0
        if self.alpha <= 0:
            if self.win.get_visible():
                self.win.hide()
                self.drawn_alpha = -1.0
            return True
        if self.drawn_for is None or now - self.mon_checked > 1.0:  # xdotool again: not every tick
            self.mon_checked = now
            self.mon_now = self.game_monitor()
        mon = self.mon_now
        geo = mon.get_geometry() if mon is not None else None
        key = ((geo.x, geo.y, geo.width, geo.height) if geo else None, self.scale)
        if self.face is None or self.drawn_for != key:
            self._render(geo.height if geo else 1080)
            self.drawn_for = key
            if mon is not None and mon is not self.monitor:
                self.monitor = mon
                GtkLayerShell.set_monitor(self.win, mon)
            GtkLayerShell.set_margin(self.win, GtkLayerShell.Edge.TOP, int(36 * self._s(geo.height if geo else 1080)))
            self.win.set_size_request(self.face.get_width(), self.face.get_height())
            self.win.resize(self.face.get_width(), self.face.get_height())
            self.win.queue_draw()
        elif abs(self.alpha - self.drawn_alpha) > 0.001:
            self.win.queue_draw()
        if not self.win.get_visible():
            self.win.show()
        return True

    def _draw(self, _w, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        if self.face is not None and self.alpha > 0:
            cr.set_operator(cairo.OPERATOR_OVER)
            cr.set_source_surface(self.face, 0, 0)
            cr.paint_with_alpha(self.alpha)
        self.drawn_alpha = self.alpha
        return True

    # ---- the banner, as the C# Render ----------------------------------------
    #   MEDICAL BEACON                         ANSWER IN SPOONER SYSTEMS
    #   xX_AltFours_The_Longest_Xx
    #   needs medical assistance
    #   LOCATION  Stanton - ArcCorp Mining Area 141 ... (wraps to two lines)
    def _s(self, screen_h):
        return max(0.8, min(2.5, screen_h / 1080.0)) * self.scale

    @staticmethod
    def _layout(cr, text, px, bold, width, lines=1, align=Pango.Alignment.LEFT):
        ctx = fontmap().create_context()
        PangoCairo.update_context(cr, ctx)
        lay = Pango.Layout.new(ctx)
        fd = Pango.FontDescription()
        fd.set_family(FAMILY + ",Bahnschrift,DejaVu Sans Condensed,Sans")
        fd.set_weight(Pango.Weight.BOLD if bold else Pango.Weight.NORMAL)
        fd.set_absolute_size(px * Pango.SCALE)
        lay.set_font_description(fd)
        lay.set_text(text, -1)
        lay.set_width(int(max(1, width) * Pango.SCALE))
        lay.set_alignment(align)
        if lines == 1:
            lay.set_wrap(Pango.WrapMode.CHAR)
            lay.set_ellipsize(Pango.EllipsizeMode.END)
            lay.set_height(-1)
        else:
            lay.set_wrap(Pango.WrapMode.WORD)
            lay.set_ellipsize(Pango.EllipsizeMode.END)
            lay.set_height(-lines)
        return lay

    def _render(self, screen_h):
        s = self._s(screen_h)
        w = int(680 * s)
        acc = tuple(c / 255.0 for c in ACCENT.get(self.kind, CYAN))
        pad_x, pad_t = 24 * s, 14 * s
        tw = w - pad_x - 18 * s
        probe = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
        label_w = place_h = 0.0
        if self.place:
            label_w = self._layout(probe, spaced("LOCATION"), 11.5 * s, True, 10000).get_pixel_size()[0] + 8 * s
            place_h = self._layout(probe, self.place, 17 * s, False, tw - label_w, lines=2).get_pixel_size()[1]
        y_title = pad_t
        y_name = y_title + 20 * s
        y_what = y_name + 33 * s
        y_place = y_what + (26 * s if self.what else 0)
        h = int(y_place + (place_h + 6 * s if self.place else 0) + 16 * s)

        face = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(face)
        r, pad = 10 * s, 2 * s
        bx, by, bw, bh = pad, pad, w - 2 * pad, h - 2 * pad
        self._round(cr, bx, by, bw, bh, r)
        cr.set_source_rgba(*FILL)
        cr.fill()
        cr.save()                       # the accent stripe, inside the rounded box
        self._round(cr, bx, by, bw, bh, r)
        cr.clip()
        cr.set_source_rgb(*acc)
        cr.rectangle(bx, by, 7 * s, bh)
        cr.fill()
        cr.restore()
        self._round(cr, bx, by, bw, bh, r)
        cr.set_source_rgba(acc[0], acc[1], acc[2], 230 / 255)
        cr.set_line_width(1.6 * s)
        cr.stroke()

        def text(lay, x, y, rgb):
            cr.move_to(x, y)
            cr.set_source_rgb(*rgb)
            PangoCairo.show_layout(cr, lay)

        title_rgb = acc if (self.kind in ("medical", "fight", "mining") or self.info) else AMBER
        text(self._layout(cr, spaced(self.title), 13 * s, True, tw * 0.55), pad_x, y_title, title_rgb)
        hint = spaced("SPOONER SYSTEMS" if self.info else "ANSWER IN SPOONER SYSTEMS")
        text(self._layout(cr, hint, 11.5 * s, True, tw * 0.55, align=Pango.Alignment.RIGHT),
             pad_x + tw * 0.45, y_title + 1 * s, HINT)
        text(self._layout(cr, self.name or self.what, 28 * s, True, tw), pad_x, y_name, WHITE)
        if self.name and self.what:
            text(self._layout(cr, self.what, 19 * s, False, tw), pad_x, y_what, WHAT)
        if self.place:
            text(self._layout(cr, spaced("LOCATION"), 11.5 * s, True, label_w), pad_x, y_place + 4 * s, HINT)
            text(self._layout(cr, self.place, 17 * s, False, tw - label_w, lines=2), pad_x + label_w, y_place, WHITE)
        face.flush()
        self.face = face

    @staticmethod
    def _round(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()
