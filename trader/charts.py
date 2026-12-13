"""Candlestick chart images for the vision model (and for you): daily (90 days) + 15-minute (last 24 h) with
EMA 21/50, Bollinger Bands, support/resistance, volume and RSI. Pure Pillow, no plotting library needed."""
from __future__ import annotations

import base64
import io

from PIL import Image, ImageDraw

from . import ta

W, H = 960, 720
BG, GRID, TXT = (13, 22, 30), (34, 52, 66), (200, 214, 224)
UP, DOWN = (62, 207, 142), (255, 107, 107)


def _panel(d: ImageDraw.ImageDraw, bars: list[dict], box: tuple, title: str, levels: dict | None, rsi_box: tuple | None):
    x0, y0, x1, y1 = box
    d.rectangle(box, outline=GRID)
    d.text((x0 + 6, y0 + 4), title, fill=TXT)
    if len(bars) < 5:
        d.text((x0 + 6, y0 + 24), "not enough data", fill=TXT)
        return
    closes = [float(b["c"]) for b in bars]
    hi = max(float(b["h"] or b["c"]) for b in bars)
    lo = min(float(b["l"] or b["c"]) for b in bars)
    for lv in (levels or {}).get("support", [])[:2] + (levels or {}).get("resistance", [])[:2]:
        hi, lo = max(hi, lv), min(lo, lv)
    pad = (hi - lo) * 0.06 or 1
    hi, lo = hi + pad, lo - pad
    vol_h = (y1 - y0) * 0.18
    top, bot = y0 + 20, y1 - vol_h - 4
    n = len(bars)
    cw = (x1 - x0 - 60) / n
    Y = lambda v: bot - (v - lo) / (hi - lo) * (bot - top)  # noqa: E731
    X = lambda i: x0 + 4 + i * cw + cw / 2  # noqa: E731
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        d.line((x0, Y(v), x1 - 56, Y(v)), fill=GRID)
        d.text((x1 - 54, Y(v) - 6), f"{v:,.4g}", fill=TXT)
    for kind, color in (("support", (62, 207, 142)), ("resistance", (255, 107, 107))):
        for lv in (levels or {}).get(kind, [])[:2]:
            for xx in range(int(x0), int(x1 - 56), 8):
                d.line((xx, Y(lv), xx + 4, Y(lv)), fill=color)
    bb_u, bb_l = [], []
    for i in range(n):
        w = closes[max(0, i - 19):i + 1]
        m = sum(w) / len(w)
        sd = (sum((x - m) ** 2 for x in w) / len(w)) ** 0.5
        bb_u.append(m + 2 * sd)
        bb_l.append(m - 2 * sd)
    for series, color in ((bb_u, (90, 110, 125)), (bb_l, (90, 110, 125)), (ta.ema(closes, 21), (78, 168, 255)),
                          (ta.ema(closes, 50), (245, 166, 35))):
        d.line([(X(i), Y(v)) for i, v in enumerate(series)], fill=color, width=2 if color != (90, 110, 125) else 1)
    vmax = max(float(b.get("v") or 0) for b in bars) or 1
    for i, b in enumerate(bars):
        o, h, l, c = (float(b[k] or b["c"]) for k in ("o", "h", "l", "c"))
        col = UP if c >= o else DOWN
        d.line((X(i), Y(h), X(i), Y(l)), fill=col)
        d.rectangle((X(i) - max(cw * 0.35, 1), Y(max(o, c)), X(i) + max(cw * 0.35, 1), Y(min(o, c)) + 1), fill=col)
        vh = float(b.get("v") or 0) / vmax * vol_h
        d.rectangle((X(i) - max(cw * 0.35, 1), y1 - vh, X(i) + max(cw * 0.35, 1), y1), fill=col + (0,) if False else col)
    if rsi_box:
        rx0, ry0, rx1, ry1 = rsi_box
        d.rectangle(rsi_box, outline=GRID)
        d.text((rx0 + 6, ry0 + 2), "RSI 14", fill=TXT)
        ry = lambda v: ry1 - v / 100 * (ry1 - ry0)  # noqa: E731
        for lvl in (30, 70):
            d.line((rx0, ry(lvl), rx1 - 56, ry(lvl)), fill=GRID)
            d.text((rx1 - 54, ry(lvl) - 6), str(lvl), fill=TXT)
        pts = [(X(i), ry(r)) for i in range(15, n) if (r := ta.rsi(closes[:i + 1])) is not None]
        if len(pts) > 1:
            d.line(pts, fill=(179, 146, 240), width=2)


def render(symbol: str, bars_15m: list[dict], daily: list[dict], tech: dict | None) -> bytes:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((10, 6), f"{symbol}  |  blue EMA21, orange EMA50, grey Bollinger 20/2, green/red dashed support/resistance",
           fill=TXT)
    _panel(d, daily[-90:], (8, 24, W - 8, 330), f"{symbol} DAILY (last 90 days)", None, None)
    _panel(d, bars_15m[-96:], (8, 340, W - 8, 610), f"{symbol} 15-MINUTE (last 24 hours)",
           (tech or {}).get("levels"), (8, 616, W - 8, H - 6))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def b64(png: bytes) -> str:
    return base64.b64encode(png).decode()
