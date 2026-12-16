"""Draws three original demo P&IDs (free to share) for showing the app: ISA-style symbols, tags,
line numbers, equipment data and a title block, on a 3400 x 2200 px white sheet like the samples.

  python -m tools.make_demo_pids            # -> pids/demo/*.png
  python -m tools.make_demo_pids --out DIR

Sheets: 1 inlet gas scrubber + condensate pumps, 2 crude transfer pumps + product cooler,
3 gas compressor skid. Drawn from scratch here (no source drawing), so the images are the user's own.
"""
import argparse
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.core.config import PROJECT_DIR

W, H = 3400, 2200
INK, PAPER = (0, 0, 0), (255, 255, 255)
PIPE_W, THIN, SIGNAL_W = 5, 3, 3
# Arial (or a metric-compatible stand-in) per OS: the first file found wins.
FONT_FILES = {
    "regular": [
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),  # macOS
        Path("/Library/Fonts/Arial.ttf"),
        Path("/usr/share/fonts/truetype/msttcorefonts/Arial.ttf"),  # Linux
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ],
    "bold": [
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
        Path("/Library/Fonts/Arial Bold.ttf"),
        Path("/usr/share/fonts/truetype/msttcorefonts/Arial_Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ],
}


def _font(style: str, size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_FILES[style]:
        try:
            return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    return ImageFont.load_default(size)


F_TEXT = _font("regular", 26)
F_SMALL = _font("regular", 22)
F_TAG = _font("bold", 30)
F_BUBBLE = _font("bold", 23)
F_TITLE = _font("bold", 40)


class Sheet:
    def __init__(self):
        self.img = Image.new("RGB", (W, H), PAPER)
        self.d = ImageDraw.Draw(self.img)

    # --- lines -------------------------------------------------------------------------------
    def pipe(self, pts, arrow=True, label=None, label_at=0, width=PIPE_W):
        """Process line through `pts`; flow arrow at the end; line number over segment `label_at`."""
        self.d.line(pts, fill=INK, width=width, joint="curve")
        if arrow:
            self.arrow(pts[-2], pts[-1])
        if label:
            (x0, y0), (x1, y1) = pts[label_at], pts[label_at + 1]
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            if y0 == y1:
                self.d.text((mx, my - 24), label, font=F_SMALL, fill=INK, anchor="mm")
            else:
                self.d.text((mx + 14, my), label, font=F_SMALL, fill=INK, anchor="lm")

    def arrow(self, a, b, size=20):
        ang = math.atan2(b[1] - a[1], b[0] - a[0])
        tip = (b[0] - math.cos(ang) * 4, b[1] - math.sin(ang) * 4)
        left = (tip[0] - size * math.cos(ang) + size * 0.5 * math.sin(ang),
                tip[1] - size * math.sin(ang) - size * 0.5 * math.cos(ang))
        right = (tip[0] - size * math.cos(ang) - size * 0.5 * math.sin(ang),
                 tip[1] - size * math.sin(ang) + size * 0.5 * math.cos(ang))
        self.d.polygon([tip, left, right], fill=INK)

    def signal(self, pts, dash=16, gap=10):
        """Electronic signal: dashed line."""
        for a, b in zip(pts, pts[1:]):
            length = math.dist(a, b)
            ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
            pos = 0.0
            while pos < length:
                end = min(pos + dash, length)
                self.d.line([(a[0] + ux * pos, a[1] + uy * pos), (a[0] + ux * end, a[1] + uy * end)],
                            fill=INK, width=SIGNAL_W)
                pos += dash + gap

    # --- valves (drawn over the pipe) --------------------------------------------------------------
    def _bowtie(self, x, y, vertical, s=24, h=16, fill_left=False):
        if vertical:
            a = [(x - h, y - s), (x + h, y - s), (x, y)]
            b = [(x - h, y + s), (x + h, y + s), (x, y)]
        else:
            a = [(x - s, y - h), (x - s, y + h), (x, y)]
            b = [(x + s, y - h), (x + s, y + h), (x, y)]
        self.d.polygon(a, fill=INK if fill_left else PAPER, outline=INK, width=THIN)
        self.d.polygon(b, fill=PAPER, outline=INK, width=THIN)

    def gate(self, x, y, vertical=False):
        self._bowtie(x, y, vertical)

    def ball(self, x, y, vertical=False):
        self._bowtie(x, y, vertical)
        self.d.ellipse([x - 9, y - 9, x + 9, y + 9], fill=INK)

    def check(self, x, y, vertical=False):
        """Check valve: bowtie with the inlet half filled, flow toward the open half."""
        self._bowtie(x, y, vertical, fill_left=True)

    def control(self, x, y, tag, vertical=False, side=1):
        """Control valve: bowtie, stem and diaphragm actuator; tag next to it."""
        self._bowtie(x, y, vertical)
        if vertical:
            sx = x + side * 52
            self.d.line([(x, y), (sx, y)], fill=INK, width=THIN)
            box = [sx, y - 26, sx + 26, y + 26] if side > 0 else [sx - 26, y - 26, sx, y + 26]
            self.d.pieslice(box, -90 if side > 0 else 90, 90 if side > 0 else 270, fill=PAPER, outline=INK,
                            width=THIN)
            self.d.line([(sx, y - 26), (sx, y + 26)], fill=INK, width=THIN)
            self.d.text((x + side * 30, y + 52), tag, font=F_SMALL, fill=INK, anchor="mm")
        else:
            self.d.line([(x, y), (x, y - 52)], fill=INK, width=THIN)
            self.d.pieslice([x - 26, y - 78, x + 26, y - 26], 180, 360, fill=PAPER, outline=INK, width=THIN)
            self.d.line([(x - 26, y - 52), (x + 26, y - 52)], fill=INK, width=THIN)
            self.d.text((x, y + 46), tag, font=F_SMALL, fill=INK, anchor="mm")
        return (x, y - 78) if not vertical else (x + side * 78, y)  # actuator top / end (signal target)

    def psv(self, x, y, tag, outlet=-1):
        """Relief valve: inlet from below, outlet to the side (`outlet` -1 left / 1 right), spring on top."""
        s, h = 24, 16
        self.d.polygon([(x - h, y + s), (x + h, y + s), (x, y)], fill=PAPER, outline=INK, width=THIN)
        self.d.polygon([(x + outlet * s, y - h), (x + outlet * s, y + h), (x, y)], fill=PAPER, outline=INK,
                       width=THIN)
        zig = [(x, y)] + [(x + (10 if i % 2 else -10), y - 10 - i * 9) for i in range(6)] + [(x, y - 66)]
        self.d.line(zig, fill=INK, width=THIN)
        self.d.text((x - outlet * 20, y - 90), tag, font=F_SMALL, fill=INK, anchor="mm")

    # --- instruments ---------------------------------------------------------------------------------
    def bubble(self, x, y, letters, number, panel=False, r=44):
        self.d.ellipse([x - r, y - r, x + r, y + r], fill=PAPER, outline=INK, width=THIN)
        if panel:
            self.d.line([(x - r, y), (x + r, y)], fill=INK, width=THIN)
        self.d.text((x, y - 13), letters, font=F_BUBBLE, fill=INK, anchor="mm")
        self.d.text((x, y + 15), number, font=F_BUBBLE, fill=INK, anchor="mm")

    def tap(self, a, b):
        """Process connection from the line / vessel to an instrument."""
        self.d.line([a, b], fill=INK, width=THIN)

    # --- equipment ------------------------------------------------------------------------------------
    def vessel_v(self, cx, top, w, h):
        x0, x1, hh = cx - w / 2, cx + w / 2, w * 0.3
        self.d.rectangle([x0, top, x1, top + h], fill=PAPER, outline=INK, width=PIPE_W)
        self.d.chord([x0, top - hh, x1, top + hh], 180, 360, fill=PAPER, outline=INK, width=PIPE_W)
        self.d.chord([x0, top + h - hh, x1, top + h + hh], 0, 180, fill=PAPER, outline=INK, width=PIPE_W)
        for yy in (top, top + h):
            self.d.line([(x0, yy), (x1, yy)], fill=INK, width=THIN)

    def tank(self, x0, top, w, h):
        self.d.rectangle([x0, top, x0 + w, top + h], fill=PAPER, outline=INK, width=PIPE_W)
        self.d.line([(x0, top), (x0 + w / 2, top - 80), (x0 + w, top)], fill=INK, width=PIPE_W)

    def pump(self, cx, cy, r=60):
        """Centrifugal pump: suction into the left side, discharge nozzle tangent at the top (returns its end)."""
        self.d.line([(cx - r * 0.7, cy + r * 0.7), (cx - r - 10, cy + r + 20), (cx + r + 10, cy + r + 20),
                     (cx + r * 0.7, cy + r * 0.7)], fill=INK, width=THIN)
        self.d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=PAPER, outline=INK, width=PIPE_W)
        self.d.line([(cx, cy - r), (cx + r + 20, cy - r)], fill=INK, width=PIPE_W)
        return cx + r + 20, cy - r

    def compressor(self, x0, cy, length=300):
        self.d.polygon([(x0, cy - 110), (x0 + length, cy - 55), (x0 + length, cy + 55), (x0, cy + 110)],
                       fill=PAPER, outline=INK, width=PIPE_W)
        mx = x0 + length / 2
        self.d.line([(mx, cy + 85), (mx, cy + 170)], fill=INK, width=THIN)  # shaft to the driver
        self.d.ellipse([mx - 45, cy + 170, mx + 45, cy + 260], fill=PAPER, outline=INK, width=PIPE_W)
        self.d.text((mx, cy + 215), "M", font=F_TAG, fill=INK, anchor="mm")

    def exchanger(self, x0, y0, x1, y1):
        """Shell and tube: shell rectangle, channel heads, tube bundle lines."""
        self.d.rectangle([x0, y0, x1, y1], fill=PAPER, outline=INK, width=PIPE_W)
        self.d.rectangle([x0 - 60, y0 + 20, x0, y1 - 20], fill=PAPER, outline=INK, width=PIPE_W)
        self.d.rectangle([x1, y0 + 20, x1 + 60, y1 - 20], fill=PAPER, outline=INK, width=PIPE_W)
        for k in (0.35, 0.5, 0.65):
            yy = y0 + (y1 - y0) * k
            self.d.line([(x0, yy), (x1, yy)], fill=INK, width=1)

    def air_cooler(self, x0, y0, x1, y1):
        self.d.rectangle([x0, y0, x1, y1], fill=PAPER, outline=INK, width=PIPE_W)
        step = (x1 - x0) / 8
        zig = [(x0 + i * step, y0 + 20 if i % 2 else y1 - 20) for i in range(9)]
        self.d.line(zig, fill=INK, width=THIN)
        cx = (x0 + x1) / 2
        self.d.line([(cx, y1), (cx, y1 + 40)], fill=INK, width=THIN)
        self.d.ellipse([cx - 60, y1 + 40, cx + 60, y1 + 100], outline=INK, width=THIN)  # fan
        self.d.line([(cx - 50, y1 + 52), (cx + 50, y1 + 88)], fill=INK, width=THIN)
        self.d.line([(cx - 50, y1 + 88), (cx + 50, y1 + 52)], fill=INK, width=THIN)

    def gauge_glass(self, x, y0, y1, tap_x):
        self.d.line([(tap_x, y0), (x, y0)], fill=INK, width=THIN)
        self.d.line([(tap_x, y1), (x, y1)], fill=INK, width=THIN)
        self.d.rectangle([x - 14, y0, x + 14, y1], fill=PAPER, outline=INK, width=THIN)

    def offpage(self, x, y, text, sheet, direction=1):
        """Off-page connector from `x` pointing in flow direction (1 right, -1 left): sheet ref inside,
        destination text under it."""
        w, h = 150, 60
        tip = x + direction * w
        neck = tip - direction * 30
        pts = [(x, y - h / 2), (neck, y - h / 2), (tip, y), (neck, y + h / 2), (x, y + h / 2)]
        self.d.polygon(pts, fill=PAPER, outline=INK, width=THIN)
        self.d.text(((x + neck) / 2, y), sheet, font=F_SMALL, fill=INK, anchor="mm")
        for i, line in enumerate(text.split("\n")):  # destination text under the arrow
            self.d.text(((x + tip) / 2, y + 52 + 28 * i), line, font=F_TEXT, fill=INK, anchor="mm")

    # --- sheet furniture ----------------------------------------------------------------------------
    def equipment_note(self, x, y, lines):
        self.d.text((x, y), lines[0], font=F_TAG, fill=INK, anchor="mm")
        for i, line in enumerate(lines[1:], 1):
            self.d.text((x, y + 34 * i), line, font=F_TEXT, fill=INK, anchor="mm")
        width = max(self.d.textlength(t, font=F_TAG if i == 0 else F_TEXT) for i, t in enumerate(lines))
        self.d.line([(x - width / 2, y + 20), (x + width / 2, y + 20)], fill=INK, width=2)

    def frame(self, title, subtitle, number, sheet):
        self.d.rectangle([40, 40, W - 40, H - 40], outline=INK, width=6)
        self.d.rectangle([60, 60, W - 60, H - 60], outline=INK, width=2)
        x0, y0, x1, y1 = 2300, 1840, W - 60, H - 60
        self.d.rectangle([x0, y0, x1, y1], fill=PAPER, outline=INK, width=4)
        rows = [y0 + 70, y0 + 160, y0 + 230]
        for yy in rows:
            self.d.line([(x0, yy), (x1, yy)], fill=INK, width=2)
        self.d.text(((x0 + x1) / 2, y0 + 35), "PID_3D DEMO PLANT", font=F_TITLE, fill=INK, anchor="mm")
        self.d.text(((x0 + x1) / 2, y0 + 98), title, font=F_TAG, fill=INK, anchor="mm")
        self.d.text(((x0 + x1) / 2, y0 + 135), subtitle, font=F_TEXT, fill=INK, anchor="mm")
        cols = [x0 + 330, x0 + 600, x0 + 800]
        for xx in cols:
            self.d.line([(xx, rows[1]), (xx, y1)], fill=INK, width=2)
        cells = [("DWG NO.", number), ("REV", "0"), ("SHEET", f"{sheet} OF 3"), ("SCALE", "NTS")]
        for (head, val), (a, b) in zip(cells, zip([x0, *cols], [*cols, x1])):
            self.d.text(((a + b) / 2, rows[1] + 35), head, font=F_SMALL, fill=INK, anchor="mm")
            self.d.text(((a + b) / 2, rows[2] + 45), val, font=F_TAG, fill=INK, anchor="mm")
        notes = ["NOTES:", "1. ORIGINAL DEMO DRAWING, FREE TO SHARE.", "2. DIMENSIONS IN MM UNLESS NOTED.",
                 "3. INSTRUMENT SYMBOLS PER ISA-5.1."]
        for i, line in enumerate(notes):
            self.d.text((100, 1880 + 34 * i), line, font=F_TAG if i == 0 else F_TEXT, fill=INK, anchor="lm")

    def save(self, path: Path):
        self.img.save(path, optimize=True)


# --- sheet 1: inlet gas scrubber + condensate pumps -----------------------------------------------------

def sheet_scrubber() -> Sheet:
    s = Sheet()
    s.equipment_note(650, 110, ["V-201", "INLET GAS SCRUBBER", "1200 MM ID x 3600 MM T/T",
                                 "DESIGN 15 BARG @ 90 °C"])
    s.equipment_note(2350, 110, ["P-201A/B", "CONDENSATE PUMPS", "12 M3/H @ 6 BAR"])

    # inlet
    s.offpage(100, 900, "FROM WELL\nMANIFOLD", "D-102")
    s.pipe([(250, 900), (1250, 900)], label='6"-PG-201-A1', label_at=0)
    s.ball(400, 900)
    sdv = s.control(620, 900, "SDV-201")
    s.gate(1120, 900)
    s.tap((850, 900), (850, 800))
    s.bubble(850, 756, "TT", "201")
    s.bubble(620, 700, "ZSC", "201")
    s.signal([sdv, (620, 744)])

    # vessel
    s.vessel_v(1400, 520, 300, 880)
    s.d.text((1400, 960), "V-201", font=F_TAG, fill=INK, anchor="mm")

    # gas outlet -> PCV -> compressor
    s.pipe([(1400, 430), (1400, 350), (3000, 350)], label='6"-PG-202-A1', label_at=1)
    s.gate(1950, 350)
    pcv = s.control(2250, 350, "PCV-201")
    s.gate(2550, 350)
    s.offpage(3000, 350, "TO COMPRESSOR\nSUCTION", "D-103")
    s.tap((1700, 350), (1700, 264))
    s.bubble(1700, 220, "PT", "201")
    s.bubble(1980, 200, "PIC", "201", panel=True)
    s.signal([(1744, 220), (1936, 205)])
    s.signal([(2024, 200), (2250, 200), (2250, pcv[1])])

    # relief
    s.pipe([(1490, 445), (1490, 230)], arrow=False)
    s.psv(1490, 206, "PSV-201", outlet=-1)
    s.pipe([(1466, 206), (1200, 206)], arrow=True)
    s.offpage(1200, 206, "TO FLARE", "D-105", direction=-1)

    # level
    s.gauge_glass(1150, 1000, 1300, 1250)
    s.bubble(1050, 1150, "LG", "201")
    s.tap((1550, 1000), (1690, 1110))
    s.tap((1550, 1300), (1690, 1190))
    s.bubble(1720, 1150, "LT", "201")
    s.bubble(1960, 1150, "LIC", "201", panel=True)
    s.signal([(1764, 1150), (1916, 1150)])
    s.tap((1550, 1360), (1680, 1360))
    s.bubble(1724, 1360, "LSLL", "201")

    # liquid -> pumps -> level valve
    s.pipe([(1400, 1490), (1400, 1800), (2380, 1800), (2380, 1680), (2440, 1680)], label='3"-PL-203-A1',
           label_at=0)
    s.pipe([(1880, 1800), (1880, 1680), (1940, 1680)])
    s.gate(1880, 1740, vertical=True)
    s.gate(2380, 1740, vertical=True)
    da = s.pump(2000, 1680)
    db = s.pump(2500, 1680)
    s.d.text((2000, 1790), "P-201A", font=F_TAG, fill=INK, anchor="mm")
    s.d.text((2500, 1790), "P-201B", font=F_TAG, fill=INK, anchor="mm")
    s.pipe([da, (da[0] + 30, da[1]), (da[0] + 30, 1450)], arrow=False)
    s.pipe([db, (db[0] + 30, db[1]), (db[0] + 30, 1450)], arrow=False)
    s.check(da[0] + 30, 1560, vertical=True)
    s.gate(da[0] + 30, 1495, vertical=True)
    s.check(db[0] + 30, 1560, vertical=True)
    s.gate(db[0] + 30, 1495, vertical=True)
    s.pipe([(da[0] + 30, 1450), (3000, 1450)], label='2"-PL-204-A1', label_at=0)
    lv = s.control(2800, 1450, "LV-201")
    s.signal([(2004, 1150), (2800, 1150), (2800, lv[1])])
    s.offpage(3000, 1450, "TO CONDENSATE\nTANK", "D-104")
    s.tap((2920, 1450), (2920, 1550))  # flow meter after the valve
    s.bubble(2920, 1594, "FT", "202")
    s.frame("INLET GAS SCRUBBER", "AND CONDENSATE PUMPS", "PID3D-101", 1)
    return s


# --- sheet 2: crude transfer pumps + product cooler --------------------------------------------------------

def sheet_transfer() -> Sheet:
    s = Sheet()
    s.equipment_note(560, 110, ["T-301", "CRUDE SURGE TANK", "4000 MM ID x 6000 MM HIGH"])
    s.equipment_note(1250, 110, ["P-301A/B", "TRANSFER PUMPS", "40 M3/H @ 12 BAR"])
    s.equipment_note(2050, 110, ["E-301", "PRODUCT COOLER", "600 MM ID x 3000 MM T/T"])

    # tank
    s.offpage(110, 480, "FROM SEPARATOR", "D-101")
    s.pipe([(260, 480), (360, 480), (360, 655)], label='4"-P-301-B1', label_at=1)
    s.tank(250, 700, 420, 600)
    s.d.text((460, 1000), "T-301", font=F_TAG, fill=INK, anchor="mm")
    s.tap((670, 820), (760, 820))
    s.bubble(804, 820, "LT", "301")
    s.bubble(804, 640, "LAL", "301", panel=True)
    s.signal([(804, 776), (804, 684)])

    # suction header + pumps
    s.pipe([(670, 1250), (900, 1250), (900, 1700), (1040, 1700)], label='6"-P-302-B1', label_at=0)
    s.pipe([(900, 1400), (1040, 1400)])
    s.gate(970, 1400)
    s.gate(970, 1700)
    s.gate(780, 1250)
    da = s.pump(1100, 1400)
    db = s.pump(1100, 1700)
    s.d.text((1100, 1505), "P-301A", font=F_TAG, fill=INK, anchor="mm")
    s.d.text((1100, 1805), "P-301B", font=F_TAG, fill=INK, anchor="mm")
    s.pipe([da, (1420, da[1])], arrow=False)
    s.pipe([db, (1420, db[1]), (1420, 1000), (1490, 1000)], label='4"-P-303-B1', label_at=1)
    s.check(1250, da[1])
    s.gate(1340, da[1])
    s.check(1250, db[1])
    s.gate(1340, db[1])
    s.tap((1420, 1200), (1520, 1200))
    s.bubble(1564, 1200, "PI", "301")

    # cooler, tube side = product
    s.exchanger(1550, 880, 2250, 1120)
    s.d.text((1900, 1050), "E-301", font=F_TAG, fill=INK, anchor="mm")
    s.pipe([(2310, 1000), (3000, 1000)], label='4"-P-304-B1', label_at=0)
    s.tap((2450, 1000), (2450, 1086))
    s.bubble(2450, 1130, "TT", "301")
    s.bubble(2450, 1300, "TIC", "301", panel=True)
    s.signal([(2450, 1174), (2450, 1256)])
    fcv = s.control(2700, 1000, "FV-301")
    s.tap((2880, 1000), (2880, 914))
    s.bubble(2880, 870, "FT", "301")
    s.bubble(2700, 760, "FIC", "301", panel=True)
    s.signal([(2836, 870), (2780, 870), (2780, 760), (2744, 760)])
    s.signal([(2700, 804), (2700, fcv[1])])
    s.offpage(3000, 1000, "TO EXPORT\nPIPELINE", "D-401")

    # cooling water, shell side
    s.offpage(3150, 1500, "CWS FROM\nHEADER", "D-501", direction=-1)
    s.pipe([(3000, 1500), (2150, 1500), (2150, 1125)], label='3"-CW-305-A1', label_at=0)
    tcv = s.control(2450, 1500, "TV-301")
    s.signal([(2450, 1344), (2450, tcv[1])])
    s.pipe([(1750, 875), (1750, 650), (3000, 650)], label='3"-CW-306-A1', label_at=1)
    s.offpage(3000, 650, "CWR TO\nHEADER", "D-501")

    # thermal relief on the shell
    s.pipe([(2050, 875), (2050, 470)], arrow=False)
    s.psv(2050, 446, "PSV-301", outlet=1)
    s.pipe([(2074, 446), (2350, 446)])
    s.offpage(2350, 446, "TO CLOSED DRAIN", "D-601")
    s.frame("CRUDE TRANSFER PUMPS", "AND PRODUCT COOLER", "PID3D-102", 2)
    return s


# --- sheet 3: gas compressor skid ----------------------------------------------------------------------------

def sheet_compressor() -> Sheet:
    s = Sheet()
    s.equipment_note(700, 110, ["V-401", "SUCTION SCRUBBER", "900 MM ID x 2700 MM T/T"])
    s.equipment_note(1400, 110, ["K-401", "GAS COMPRESSOR", "1.2 MMSCMD, 450 KW"])
    s.equipment_note(2100, 110, ["E-401", "DISCHARGE AIR COOLER", "2 FANS, 30 KW"])
    s.equipment_note(2750, 110, ["V-402", "DISCHARGE KO DRUM", "750 MM ID x 2400 MM T/T"])

    # suction scrubber
    s.offpage(120, 800, "FROM INLET\nSCRUBBER", "D-101")
    s.pipe([(270, 800), (600, 800)], label='8"-PG-401-C1', label_at=0)
    sdv = s.control(420, 800, "SDV-401")
    s.signal([sdv, (420, 650)])
    s.bubble(420, 606, "ZSC", "401")
    s.vessel_v(750, 560, 300, 600)
    s.d.text((750, 860), "V-401", font=F_TAG, fill=INK, anchor="mm")
    s.tap((600, 980), (524, 1040))
    s.bubble(480, 1060, "LT", "401")
    s.pipe([(750, 1250), (750, 1450), (300, 1450)], label='2"-PL-402-C1', label_at=1)
    lv1 = s.control(520, 1450, "LV-401")
    s.signal([(480, 1104), (480, 1300), (520, 1300), (520, lv1[1])])
    s.offpage(300, 1450, "TO CLOSED\nDRAIN", "D-601", direction=-1)

    # compressor suction / discharge
    s.pipe([(750, 470), (750, 380), (1100, 380), (1100, 900), (1250, 900)], label='8"-PG-403-C1', label_at=1)
    s.tap((880, 380), (880, 294))
    s.bubble(880, 250, "FT", "401")
    s.tap((1010, 380), (1010, 294))
    s.bubble(1010, 250, "PT", "401")
    s.compressor(1250, 900)
    s.d.text((1400, 745), "K-401", font=F_TAG, fill=INK, anchor="mm")
    s.pipe([(1550, 900), (1850, 900)], label='6"-PG-404-D1', label_at=0)
    s.tap((1620, 900), (1620, 814))
    s.bubble(1620, 770, "PT", "402")
    s.tap((1760, 900), (1760, 814))
    s.bubble(1760, 770, "TT", "402")

    # cooler -> KO drum
    s.air_cooler(1850, 840, 2350, 960)
    s.d.text((2100, 800), "E-401", font=F_TAG, fill=INK, anchor="mm")
    s.pipe([(2350, 900), (2600, 900)])
    s.tap((2520, 900), (2520, 814))
    s.bubble(2520, 770, "TT", "403")
    s.vessel_v(2750, 640, 300, 520)
    s.d.text((2750, 900), "V-402", font=F_TAG, fill=INK, anchor="mm")

    # anti-surge recycle
    s.pipe([(2420, 900), (2420, 1550), (1100, 1550), (1100, 905)], label='4"-PG-405-D1', label_at=1)
    fv = s.control(1800, 1550, "FV-401")
    s.bubble(1800, 1330, "FIC", "401", panel=True)
    s.signal([(1800, 1374), (1800, fv[1])])
    s.signal([(924, 250), (960, 250)])  # FT-401 -> PT-401 compensation link
    s.signal([(880, 294), (880, 330), (1180, 330), (1180, 1330), (1756, 1330)])

    # discharge gas + relief
    s.pipe([(2750, 550), (2750, 380), (3050, 380)], label='6"-PG-406-D1', label_at=1)
    s.check(2900, 380)
    s.gate(2990, 380)
    s.offpage(3050, 380, "TO EXPORT\nPIPELINE", "D-701")
    s.pipe([(2670, 575), (2670, 444)], arrow=False)
    s.psv(2670, 420, "PSV-402", outlet=-1)
    s.pipe([(2646, 420), (2400, 420)])
    s.offpage(2400, 420, "TO FLARE", "D-105", direction=-1)

    # KO drum liquid
    s.tap((2900, 1000), (2986, 1040))
    s.bubble(3030, 1060, "LT", "402")
    s.pipe([(2750, 1250), (2750, 1700), (3050, 1700)], label='2"-PL-407-D1', label_at=0)
    lv2 = s.control(2900, 1700, "LV-402")
    s.signal([(3030, 1104), (3030, 1560), (2900, 1560), (2900, lv2[1])])
    s.offpage(3050, 1700, "TO CLOSED\nDRAIN", "D-601")
    s.frame("GAS COMPRESSOR SKID", "SUCTION, COMPRESSION, COOLING", "PID3D-103", 3)
    return s


SHEETS = {
    "11_Demo_Inlet_Scrubber.png": sheet_scrubber,
    "12_Demo_Transfer_Pumps_Cooler.png": sheet_transfer,
    "13_Demo_Gas_Compressor_Skid.png": sheet_compressor,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=PROJECT_DIR / "pids" / "demo")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    for name, draw in SHEETS.items():
        draw().save(args.out / name)
        print(args.out / name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
