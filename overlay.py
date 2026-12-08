"""Overlays drawn into the picture itself (address bar, settings panel, toast),
so they are readable at any terminal font size.

Everything is drawn on a canvas with square pixels (the picture's real
proportions) and squeezed to the sub-pixel grid afterwards, so letters keep
their shape whatever the cell aspect and alphabet.
"""
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT = r"C:\Windows\Fonts\segoeui.ttf"
FONT_SEMIBOLD = r"C:\Windows\Fonts\seguisb.ttf"

BG = (22, 24, 31)
CARD = (30, 33, 42)
ROW_SEL = (44, 60, 100)
LINE = (62, 68, 84)
ACCENT = (96, 148, 255)
TEXT = (236, 239, 245)
MUTED = (148, 156, 175)

_fonts = {}


def font(size, bold=False):
    k = (size, bold)
    f = _fonts.get(k)
    if f is None:
        f = _fonts[k] = ImageFont.truetype(FONT_SEMIBOLD if bold else FONT, max(6, int(size)))
    return f


class Layer:
    """An RGBA overlay at grid resolution plus where its clickable rows are."""

    def __init__(self, rgba, rows=None):
        self.rows = rows or []  # (y0, y1, x0, x1, index) in canvas pixels
        # only the part with paint is blended (the SideViewer handle is a small corner of the page)
        ys, xs = np.nonzero(rgba[..., 3] > 0)
        if len(ys) == 0:
            self.box = None
            return
        y0, y1, x0, x1 = int(ys.min()), int(ys.max()) + 1, int(xs.min()), int(xs.max()) + 1
        self.box = (y0, y1, x0, x1)
        sub = rgba[y0:y1, x0:x1]
        a = sub[..., 3:4].astype(np.uint16)
        # premultiplied once; apply() is then two saturating uint8 passes in OpenCV (numpy uint16 took ~70 ms
        # for a whole 1080p frame)
        self.pre = ((sub[..., :3].astype(np.uint16) * a + 127) // 255).astype(np.uint8)
        self.inv = np.repeat(255 - a, 3, axis=2).astype(np.uint8)

    def apply(self, img):
        """Blends into img (which must be ours to change) and returns it. img may have 3 or 4 channels
        (BGRA from Electron: the 4th is left as it is); its channel order must be the layer's."""
        if self.box is None:
            return img
        y0, y1, x0, x1 = self.box
        part = img[y0:y1, x0:x1]
        pre, inv = self.pre, self.inv
        if img.ndim == 3 and img.shape[2] == 4:
            if getattr(self, "_four", None) is None:
                self._four = (np.dstack([pre, np.zeros(pre.shape[:2], np.uint8)]),
                              np.dstack([inv, np.full(inv.shape[:2], 255, np.uint8)]))
            pre, inv = self._four
        img[y0:y1, x0:x1] = cv2.add(cv2.multiply(part, inv, scale=1 / 255), pre)
        return img


def _canvas(tw, th, sub_aspect):
    ph = max(1, round(th * sub_aspect))
    im = Image.new("RGBA", (tw, ph), (0, 0, 0, 0))
    return im, ImageDraw.Draw(im), ph


def _finish(im, tw, th, rows=None):
    arr = np.asarray(im)
    small = cv2.resize(arr, (tw, th), interpolation=cv2.INTER_AREA)
    return Layer(small, rows)


def _unit(tw, ph):
    return max(8, min(ph / 22, tw / 46))


def _search_icon(d, cx, cy, r, color, w):
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color, width=w)
    k = r * 0.72
    d.line([cx + k, cy + k, cx + r * 1.7, cy + r * 1.7], fill=color, width=w)


def address_bar(tw, th, sub_aspect, text, hint):
    im, d, ph = _canvas(tw, th, sub_aspect)
    u = _unit(tw, ph)
    d.rectangle([0, 0, tw, ph], fill=(0, 0, 0, 90))
    bw = min(tw * 0.86, u * 44)
    bh = u * 3.4
    x0 = (tw - bw) / 2
    y0 = ph * 0.1
    d.rounded_rectangle([x0 - 2, y0 - 2, x0 + bw + 2, y0 + bh + 2], radius=bh / 2 + 2, fill=ACCENT + (255,))
    d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=bh / 2, fill=BG + (250,))
    ir = u * 0.62
    _search_icon(d, x0 + bh * 0.55, y0 + bh / 2 - ir * 0.25, ir, MUTED + (255,), max(2, int(u / 6)))
    f = font(u * 1.45)
    tx = x0 + bh * 1.05
    avail = x0 + bw - bh * 0.5 - tx
    shown = text
    while shown and d.textlength(shown, font=f) > avail - u:
        shown = shown[1:]  # keep the end (where the cursor is) visible
    ty = y0 + bh / 2
    if shown:
        d.text((tx, ty), shown, font=f, fill=TEXT + (255,), anchor="lm")
    else:
        d.text((tx, ty), "Busca o escribe una dirección", font=f, fill=MUTED + (255,), anchor="lm")
    cx = tx + (d.textlength(shown, font=f) if shown else 0) + u * 0.15
    d.rectangle([cx, ty - u * 0.85, cx + max(2, u / 7), ty + u * 0.85], fill=ACCENT + (255,))
    d.text((tw / 2, y0 + bh + u * 1.1), hint, font=font(u * 0.9), fill=(230, 233, 240, 230), anchor="mm")
    return _finish(im, tw, th)


def settings_panel(tw, th, sub_aspect, title, items, sel, footer):
    """items: list of (label, value text). Returns the layer; its rows map
    canvas y ranges to item indexes for the mouse."""
    im, d, ph = _canvas(tw, th, sub_aspect)
    u = _unit(tw, ph)
    d.rectangle([0, 0, tw, ph], fill=(0, 0, 0, 120))
    rh = u * 1.75
    head = u * 3.2
    foot = u * 2.4
    cw = min(tw * 0.9, u * 34)
    ch = head + rh * len(items) + foot
    scale = 1.0
    if ch > ph * 0.94:  # too many rows for this height: shrink everything
        scale = ph * 0.94 / ch
        u *= scale
        rh, head, foot, ch = rh * scale, head * scale, foot * scale, ch * scale
        cw = min(tw * 0.9, u * 34)
    x0 = (tw - cw) / 2
    y0 = (ph - ch) / 2
    d.rounded_rectangle([x0, y0, x0 + cw, y0 + ch], radius=u * 0.9, fill=CARD + (248,), outline=LINE + (255,),
                        width=max(1, int(u / 10)))
    d.text((x0 + u * 1.2, y0 + head / 2), title, font=font(u * 1.35, True), fill=TEXT + (255,), anchor="lm")
    d.line([x0 + u * 0.6, y0 + head - 1, x0 + cw - u * 0.6, y0 + head - 1], fill=LINE + (255,),
           width=max(1, int(u / 12)))
    fl, fv = font(u * 0.98), font(u * 0.98, True)
    rows = []
    for i, (label, value) in enumerate(items):
        ry = y0 + head + i * rh
        if i == sel:
            d.rounded_rectangle([x0 + u * 0.45, ry + u * 0.12, x0 + cw - u * 0.45, ry + rh - u * 0.12],
                                radius=u * 0.45, fill=ROW_SEL + (255,))
            d.rectangle([x0 + u * 0.45, ry + u * 0.35, x0 + u * 0.45 + max(2, u / 6), ry + rh - u * 0.35],
                        fill=ACCENT + (255,))
        cy = ry + rh / 2
        d.text((x0 + u * 1.2, cy), label, font=fl, fill=(TEXT if i == sel else MUTED) + (255,), anchor="lm")
        if value is not None:
            right = x0 + cw - u * 1.2
            arrows = i == sel
            vx = right - (u * 1.1 if arrows else 0)
            d.text((vx, cy), value, font=fv, fill=TEXT + (255,), anchor="rm")
            if arrows:
                vw = d.textlength(value, font=fv)
                d.text((vx - vw - u * 0.5, cy), "\u2039", font=fv, fill=ACCENT + (255,), anchor="rm")
                d.text((right, cy), "\u203a", font=fv, fill=ACCENT + (255,), anchor="rm")
        rows.append((ry, ry + rh, x0, x0 + cw, i))
    d.text((tw / 2, y0 + ch - foot / 2), footer, font=font(u * 0.82), fill=MUTED + (255,), anchor="mm")
    return _finish(im, tw, th, rows)


def toast(tw, th, sub_aspect, text):
    im, d, ph = _canvas(tw, th, sub_aspect)
    u = _unit(tw, ph)
    f = font(u * 1.05)
    w = d.textlength(text, font=f) + u * 2.4
    w = min(w, tw * 0.9)
    h = u * 2.4
    x0 = (tw - w) / 2
    y0 = ph - h - u * 1.2
    d.rounded_rectangle([x0, y0, x0 + w, y0 + h], radius=h / 2, fill=CARD + (240,), outline=LINE + (255,),
                        width=max(1, int(u / 10)))
    d.text((tw / 2, y0 + h / 2), text, font=f, fill=TEXT + (255,), anchor="mm")
    return _finish(im, tw, th)
