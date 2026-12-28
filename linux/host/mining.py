#!/usr/bin/env python3
# The mining scanner, Linux way (stands in for MiningScanner / RockReader /
# RefineryReader in src/SpoonerSystems.cs, which read with Windows.Media.Ocr).
#
# Same job: read the RS number off the scan screen, the rock's numbers off the
# SCAN RESULTS panel (MINING > BREAK), the lists under them (WHAT IT IS) and
# the refinery terminal's orders. Same rules where they matter: a number counts
# once it reads the same twice in a row, the rock's numbers must agree twice
# before the page hears of them, and the rock is "gone" after a short miss
# window. Same messages to the page (scan / rock / rock-gone / rock-lists /
# refinery), built by the host in spooner_host.py.
#
# What changes is how the picture is read:
#   - the game window (XWayland) is grabbed with ImageMagick's
#     `import -window <id> png:-` (ffmpeg x11grab does not work in a Wayland
#     session; import does, through XWayland);
#   - OCR is tesseract: plain text with a digit whitelist for the numbers, TSV
#     output when word positions are needed (the panel's title);
#   - eng.traineddata is bundled in linux/tessdata (TESSDATA_PREFIX is pointed
#     there when it is present); any other installed language is a fallback.
#
# Best-effort, and said so: the C# matches digits glyph by glyph and colours
# the resistance red/green; this reads them as text, so side is always 0,
# extraction mode is not read, and the lists/refinery lines are parsed loosely.
# Nothing is saved and nothing leaves the PC: every picture is read in memory
# and dropped, like the Windows one.

import io
import os
import re
import subprocess
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TESSDATA = os.path.join(os.path.dirname(HERE), "tessdata")

# the RS number, as the C# reads it: 1-3 digits, a point or comma, 3 digits
NUM_RE = re.compile(r"(?<![\d.,])(\d{1,3})[.,] ?(\d{3})(?![\d.,])")


def _env():
    env = dict(os.environ)
    if os.path.exists(os.path.join(TESSDATA, "eng.traineddata")):
        env["TESSDATA_PREFIX"] = TESSDATA
    return env


def tesseract_lang():
    # eng if we have it (bundled or system), else the first language installed
    for d in (TESSDATA, "/usr/share/tessdata"):
        if os.path.exists(os.path.join(d, "eng.traineddata")):
            return "eng"
    try:
        for f in sorted(os.listdir("/usr/share/tessdata")):
            if f.endswith(".traineddata") and f != "osd.traineddata":
                return f[:-10]
    except OSError:
        pass
    return None


def grab_window(wid):
    # the window as it is now, as PNG bytes (import works for XWayland windows)
    try:
        p = subprocess.run(["import", "-window", str(wid), "png:-"],
                           capture_output=True, timeout=10, env=_env())
    except Exception:
        return None
    return p.stdout if p.returncode == 0 and p.stdout else None


def crop_png(data, box):
    # box: (x, y, w, h) in the picture's pixels; PIL when it is there, convert when not
    x, y, w, h = box
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im = im.crop((x, y, x + w, y + h))
        out = io.BytesIO()
        im.save(out, "PNG")
        return out.getvalue()
    except ImportError:
        pass
    try:
        p = subprocess.run(["convert", "png:-", "-crop", "%dx%d+%d+%d" % (w, h, x, y), "png:-"],
                           input=data, capture_output=True, timeout=10, env=_env())
        return p.stdout if p.returncode == 0 and p.stdout else None
    except Exception:
        return None


def ocr(data, lang, whitelist=None, tsv=False):
    cmd = ["tesseract", "stdin", "stdout"]
    if tsv:
        cmd.append("tsv")
    if whitelist:
        cmd += ["-c", "tessedit_char_whitelist=" + whitelist]
    try:
        p = subprocess.run(cmd, input=data, capture_output=True, timeout=20, env=_env())
    except Exception:
        return ""
    return p.stdout.decode("utf-8", "replace")


def tsv_words(text):
    # tesseract's TSV: level, page, block, par, line, word, left, top, width, height, conf, text
    out = []
    for line in text.splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 12 or f[0] != "5" or not f[11].strip():
            continue
        try:
            out.append((f[11].strip(), int(f[6]), int(f[7]), int(f[8]), int(f[9])))
        except ValueError:
            continue
    return out


def read_number(png):
    # the RS number off a whole-screen picture, or None (the C# regex, digit OCR)
    text = ocr(png, tesseract_lang() or "eng", whitelist="0123456789.,")
    m = NUM_RE.search(text)
    return int(m.group(1) + m.group(2)) if m else None


class MiningScanner:
    # Enabled: MINING > AUTO-READ. Wanted: the page says you're scanning (MINING
    # tab open). RefWanted: the page says you're on foot at a refinery. The
    # callbacks are set by the host (spooner_host.py) and forward to the page.
    def __init__(self, game_window, log=None):
        self.game_window = game_window  # () -> X window id of the game, or None
        self.log = log or (lambda s: None)
        self.Enabled = False
        self.Wanted = False
        self.RefWanted = False
        self.Why = "starting"
        self.on_scan = None    # (value, rock_up)
        self.on_rock = None    # (dict: mass, res, inst, side, name, extract)
        self.on_gone = None    # ()
        self.on_lists = None   # (dict: scu, comp, used, cap, cargo, mass)
        self.on_ref = None     # (dict: place, orders[{no, time, rows}], why)
        self._th = None
        self._lang = tesseract_lang() or "eng"
        # RS number: the same twice in a row counts (C# candCount)
        self._candidate = None
        self._cand_count = 0
        # the rock panel
        self._rock = None      # last (mass, res, side) read
        self._rock_same = 0
        self._rock_miss = 0
        self._rock_held = False
        self._rock_sent = ""
        self._last_list = ""
        # the refinery terminal
        self._ref_open = False
        self._ref_miss = 0
        self._ref_sent = ""

    def start(self):
        if self._th is not None:
            return
        self._th = threading.Thread(target=self._run, name="mining scanner", daemon=True)
        self._th.start()

    def _run(self):
        lang = tesseract_lang()
        if lang is None:
            self.Why = "tesseract missing"
            self.log("mining scanner: tesseract is not installed, or has no language")
            return
        self._lang = lang
        while True:
            try:
                self._step()
            except Exception as e:
                self.log("mining scanner: %s" % e)
                time.sleep(2)

    # ---- one look -----------------------------------------------------------
    def _step(self):
        if not self.Enabled:
            self.Why = "off"
            self._idle(0.4)
            return
        wid = self.game_window()
        if not wid:
            self.Why = "the game isn't in front"
            if not self.Wanted:
                self._gone("the game isn't in front")
            self._idle(0.4)
            return
        png = grab_window(wid)
        if not png:
            self.Why = "capture failed"
            self._idle(0.5)
            return
        self.Why = "reading"
        if self.RefWanted:
            self._ref_step(png)
        if self.Wanted:
            self._scan_step(png)
            self._rock_step(png)
            time.sleep(0.1)
        else:
            self._gone("not scanning")
            time.sleep(0.4)

    def _idle(self, secs):
        if self._rock_held and not self.Wanted:
            self._gone(self.Why)
        time.sleep(secs)

    def _gone(self, why):
        if not self._rock_held:
            return
        self._rock_held = False
        self._rock = None
        self._rock_same = 0
        self._rock_sent = ""
        self.log("mining scanner: the rock's details are gone (%s)" % why)
        if self.on_gone:
            self.on_gone()

    # ---- the RS number ------------------------------------------------------
    def _scan_step(self, png):
        v = read_number(png)
        if v is None:
            return
        if self._candidate is not None and v == self._candidate:
            self._cand_count += 1
        else:
            self._candidate = v
            self._cand_count = 1
        if self._cand_count >= 2 and self.on_scan:
            self.on_scan(v, self._rock_held)

    # ---- the SCAN RESULTS panel ---------------------------------------------
    def _rock_step(self, png):
        lang = self._lang
        words = tsv_words(ocr(png, lang, tsv=True))
        title = None
        for w, x, y, ww, hh in words:
            u = w.upper()
            if u.startswith("SCAN") or u.startswith("RESUL") or u == "RESULTS":
                if title is None or y < title[1]:
                    title = (x, y, ww, hh)
        if title is None:
            self._rock_miss += 1
            if self._rock_held and self._rock_miss >= 5:
                self._gone("not on screen")
            return
        self._rock_miss = 0
        tx, ty, tw, th = title
        # the panel hangs under its title (4.x draws its numbers inside the
        # title's width; best-effort boxes, the C# measures them glyph by glyph)
        panel = crop_png(png, (max(0, tx - th), max(0, ty + th // 2), tw + 2 * th, th * 12))
        if not panel:
            return
        text = ocr(panel, lang, whitelist="0123456789.%")
        mass = res = None
        inst = -1.0
        for tok in text.split():
            t = tok.strip("%.,")
            if not t.isdigit():
                continue
            n = int(t)
            if "%" in tok and res is None and n <= 100:
                res = n
            elif mass is None and n > 1:
                mass = n
        m = re.search(r"(\d+\.\d{1,2})", text)
        if m:
            inst = float(m.group(1))
        if mass is None or res is None:
            return
        # the rock's name: the strip straight under the title, letters only
        name = ""
        strip = crop_png(png, (max(0, tx - th), ty + th, tw + 2 * th, max(1, th * 2)))
        if strip:
            for ch in ocr(strip, lang, whitelist="ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
                if ch.isalpha():
                    name += ch.upper()
            name = name[:24]
        key = "%d|%d|%d" % (mass, res, 0)
        if self._rock is not None and self._rock[0] == key:
            self._rock_same += 1
        else:
            self._rock = (key, mass, res)
            self._rock_same = 1
            self._last_list = ""
        if self._rock_same >= 2:
            self._rock_held = True
            now = key + "|" + ("%.2f" % inst if inst >= 0 else "")
            if now != self._rock_sent and self.on_rock:
                self._rock_sent = now
                self.on_rock({"mass": mass, "res": res, "inst": inst, "side": 0,
                              "name": name, "extract": False})
            # WHAT IT IS: the lists under the numbers, best-effort
            if self._rock_same == 2 or time.time() - getattr(self, "_last_list_at", 0) > 2.5:
                self._lists_step(png, tx, ty, tw, th, mass)

    def _lists_step(self, png, tx, ty, tw, th, mass):
        self._last_list_at = time.time()
        region = crop_png(png, (max(0, tx - th), ty + th * 10, tw + 2 * th, th * 10))
        if not region:
            return
        text = ocr(region, self._lang)
        scu = used = cap = ""
        m = re.search(r"(\d{1,4}(?:\.\d{1,3})?)\s*SCU", text, re.I)
        if m:
            scu = m.group(1)
        m = re.search(r"(\d{1,4}\.\d{1,2})\s*/\s*(\d{1,4}\.\d{1,2})", text)
        if m:
            used, cap = m.group(1), m.group(2)
        comp = "".join(c for c in text if c.isalpha() or c == " ").upper()
        comp = re.sub(r"\s+", " ", comp).strip()[:120]
        key = "%d|%s|%s|%s|%s" % (mass, scu, comp, used, cap)
        if key == self._last_list or not (scu or used):
            return
        self._last_list = key
        if self.on_lists:
            self.on_lists({"scu": scu, "comp": comp, "used": used, "cap": cap, "cargo": ""}, mass)

    # ---- the refinery terminal ----------------------------------------------
    def _ref_step(self, png):
        # the title sits in the top middle of the screen (C# TitleArea)
        w, h = _png_size(png)
        top = crop_png(png, (w // 4, 0, w // 2, max(1, h * 36 // 100)))
        if not top:
            return
        text = ocr(top, self._lang, whitelist="ABCDEFGHIJKLMNOPQRSTUVWXYZ ")
        open_now = "REFIN" in text.upper().replace(" ", "")
        if not self._ref_open:
            if not open_now:
                return
            self._ref_open = True
            self._ref_miss = 0
            self.log("refinery terminal: open")
        full = ocr(png, self._lang)
        orders = []
        for line in full.splitlines():
            u = line.upper()
            if "PROCESS" not in u:
                continue
            t = re.search(r"\d{1,2}[:h]\s?\d{0,2}", line)
            rows = re.sub(r"[^A-Za-z0-9| .]", "", line).strip()[:120]
            orders.append({"no": len(orders) + 1, "time": t.group(0) if t else "", "rows": rows})
            if len(orders) >= 6:
                break
        if not orders and not open_now:
            self._ref_miss += 1
            if self._ref_miss >= 2:
                self._ref_open = False
                self.log("refinery terminal: gone")
            return
        self._ref_miss = 0
        place = ""
        for line in full.splitlines():
            if "REFIN" in line.upper():
                place = re.sub(r"[^A-Za-z0-9 -]", "", line).strip()[:60]
                break
        said = place + ";" + ";".join(o["time"] + o["rows"] for o in orders)
        if said == self._ref_sent:
            return
        self._ref_sent = said
        if self.on_ref:
            self.on_ref({"place": place, "orders": orders, "why": ""})


def _png_size(png):
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(png))
        return im.size
    except Exception:
        return (1920, 1080)