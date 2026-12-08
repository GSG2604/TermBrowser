"""TermBrowser: a headless Chromium page drawn as colored text in the terminal,
driven with the terminal's mouse and keyboard.

Usage: run.bat [URL] [--color ...] [--charset ...]
Keys: Ctrl+L address, Alt+Left/Right back/forward, F5 reload, Ctrl+G settings, Ctrl+Q quit.
"""
import argparse
import json
import os
import queue
import sys
import threading
import time

if "TERMBROWSER_THREADS" in os.environ:
    os.environ["TERMRENDER_THREADS"] = os.environ["TERMBROWSER_THREADS"]

# the library goes before numpy and cv2 (thread settings); venv\\Lib\\site-packages\\termrender.pth points to it
from termrender import CHARSETS, COLORS, Renderer, Settings, Stream, Terminal, warmup  # noqa: E402
from termrender.ui import UI, Button, Row, Select, Stepper, Toggle, settings_panel  # noqa: E402

import cv2  # noqa: E402

cv2.setNumThreads(2)
sys.setswitchinterval(0.001)  # a busy thread lets the others in sooner (5 ms by default, at every call into the card)

from browser import Browser, PageSource  # noqa: E402
from electron_source import ElectronBrowser, ElectronPageSource  # noqa: E402
from runlog import RunLog  # noqa: E402
from sysstats import SysStats  # noqa: E402

# controls (C0, DEL, C1) and bidi overrides out of anything a page wrote: a title like "ESC]52;c;...BEL" would
# reach the terminal as a sequence (clipboard, window title, queries whose answers come back as keys)
_UNSAFE = dict.fromkeys([*range(0x20), *range(0x7F, 0xA0), *range(0x202A, 0x202F), *range(0x2066, 0x206A)])


def clean_text(s):
    return str(s).translate(_UNSAFE)
from termrender.gilprobe import GilProbe  # noqa: E402
from terminput import ALT, CTRL, SHIFT, TermInput  # noqa: E402
import overlay  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
PROFILE_DIR = os.path.join(HERE, "profile")
ELECTRON_PROFILE_DIR = os.path.join(HERE, "profile-electron")

COLOR_MODES = COLORS
COLOR_LABEL = {"mono": "mono", "256": "256 col", "24bit": "24 bits"}
CHARSET_LABEL = {"ascii": "ascii", "blocks": "bloques", "sextants": "sextantes", "braille": "braille"}

DEFAULTS = {
    "url": "https://www.google.com",
    "color": "24bit",
    "charset": "blocks",
    "dual": True,
    "fps": 30,
    "quant": 5,
    "thr": 8,
    "cell_aspect": 2.0,
    "scale": 1.0,
    "page_width": 1280,  # page width in CSS px: smaller = everything bigger
    "contrast": 1.0,
    "gamma": 1.0,
    "boost": 0.5,
    "invert": False,
    "dither": True,
    "native": False,
    "levels": True,
    "tile_thr": 6,
    "budget": 800,
    "gap": 4,
    "full_every": 0,
    "hud": 1,
    "backend": "auto",   # who converts: auto, cpu, gpu
    "gpu_frames": True,    # Electron's frames as textures on the card (no trip through the CPU); False = bitmaps
    "engine": "electron",  # electron (our own, offscreen, frames without JPEG) or edge (headless Edge, CDP)
    "electron_exe": "",    # empty = the castlabs Electron in electron\node_modules (npm install)
}

# the library's fields in the Ctrl+G panel (termrender.ui.settings_panel); TermBrowser's own rows go after them
KIT_FIELDS = ("color", "charset", "dual", "budget", "scale", "quant", "thr", "cell_aspect", "contrast", "gamma",
              "levels", "dither")
KIT_FOOTER = "Esc o Ctrl+G cerrar"

# settings panel rows: (key, label, kind, spec)
SETTINGS = [
    ("color", "Color", "choice", (COLOR_MODES, COLOR_LABEL)),
    ("charset", "Alfabeto", "choice", (CHARSETS, CHARSET_LABEL)),
    ("dual", "Dos colores por celda", "bool", None),
    ("backend", "Motor", "choice", (("auto", "gpu", "cpu"), {"auto": "automático", "gpu": "GPU", "cpu": "CPU"})),  # backend_choices(): one per card
    ("fps", "FPS máximos", "num", (5, 5, 120, "{:.0f}")),
    ("budget", "Cupo por frame", "num", (100, 0, 5000, "{:.0f} KB")),
    ("page_width", "Ancho de página (zoom)", "num", (160, 320, 3840, "{:.0f} px")),
    ("scale", "Tamaño de la imagen", "num", (0.05, 0.1, 1.0, "pct")),
    ("quant", "Cuantización 24 bits", "num", (1, 2, 8, "{:.0f} bits")),
    ("thr", "Umbral de redibujado", "num", (2, 0, 64, "{:.0f}")),
    ("cell_aspect", "Aspecto de celda", "num", (0.05, 1.0, 3.0, "{:.2f}")),
    ("contrast", "Contraste", "num", (0.1, 0.1, 3.0, "{:.1f}")),
    ("gamma", "Gamma", "num", (0.1, 0.1, 3.0, "{:.1f}")),
    ("levels", "Autoniveles", "bool", None),
    ("dither", "Tramado (un color)", "bool", None),
    ("hud", "Barra inferior", "bool", None),
    ("full", "Redibujar pantalla", "action", None),
    ("save", "Guardar configuración", "action", None),
    ("quit", "Salir", "action", None),
]
PANEL_FOOTER = "↑↓ elegir   ←→ o rueda cambiar   Enter activar   Esc cerrar"
ADDRESS_HINT = "Enter ir   ·   Esc cancelar   ·   Ctrl+U borrar"
HINTS = "Ctrl+L dirección | Alt+flechas atrás/adelante | F5 recargar | Ctrl+G ajustes | Ctrl+Q salir"
TAB_HINTS = "Ctrl+O pestañas | Ctrl+T nueva | Ctrl+W cerrar | Ctrl+RePág/AvPág cambiar | " + HINTS

# CDP key description per terminal key name: (key, code, windows virtual key)
SPECIAL = {
    "Enter": ("Enter", "Enter", 13), "Tab": ("Tab", "Tab", 9), "Backspace": ("Backspace", "Backspace", 8),
    "Escape": ("Escape", "Escape", 27), "ArrowUp": ("ArrowUp", "ArrowUp", 38),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40), "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39), "Home": ("Home", "Home", 36), "End": ("End", "End", 35),
    "PageUp": ("PageUp", "PageUp", 33), "PageDown": ("PageDown", "PageDown", 34),
    "Insert": ("Insert", "Insert", 45), "Delete": ("Delete", "Delete", 46),
}
for _i in range(1, 13):
    SPECIAL[f"F{_i}"] = (f"F{_i}", f"F{_i}", 111 + _i)
BUTTON_BIT = {"left": 1, "right": 2, "middle": 4}


def load_config():
    st = dict(DEFAULTS)
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                st.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
        except Exception:
            pass
    return st


def save_config(st):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)


def normalize_url(text):
    t = text.strip()
    if not t:
        return ""
    if "://" in t or t.startswith(("about:", "data:", "file:")):
        return t
    if " " not in t and ("." in t or t.startswith("localhost")):
        return "https://" + t
    from urllib.parse import quote_plus
    return "https://www.google.com/search?q=" + quote_plus(t)


def char_key(ch):
    """CDP key fields for a printable character."""
    up = ch.upper()
    if "A" <= up <= "Z" and len(up) == 1:
        return ch, "Key" + up, ord(up)
    if "0" <= ch <= "9":
        return ch, "Digit" + ch, ord(ch)
    if ch == " ":
        return " ", "Space", 32
    return ch, "", 0


class Stats:
    def __init__(self):
        self.ema = {}
        self.frames = 0
        self.pushed = 0  # page frames pushed with a trace since the last log line
        self.t0 = time.perf_counter()
        self.fps = 0.0

    def add(self, **kw):
        for k, v in kw.items():
            self.ema[k] = v if k not in self.ema else self.ema[k] * 0.85 + v * 0.15
        self.frames += 1
        now = time.perf_counter()
        if now - self.t0 >= 0.5:
            self.fps = self.frames / (now - self.t0)
            self.frames = 0
            self.t0 = now

    def tick_idle(self):
        now = time.perf_counter()
        if now - self.t0 >= 1.0:
            self.fps = self.frames / (now - self.t0)
            self.frames = 0
            self.t0 = now

    def get(self, k):
        return self.ema.get(k, 0.0)


def main():
    sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Navegador en la terminal")
    ap.add_argument("url", nargs="?")
    ap.add_argument("--color", choices=COLOR_MODES)
    ap.add_argument("--charset", choices=CHARSETS)
    ap.add_argument("--fps", type=int)
    ap.add_argument("--browser", help="ruta a msedge.exe o chrome.exe")
    ap.add_argument("--engine", choices=("electron", "edge"), help="motor de la página")
    ap.add_argument("--font", help="ruta a .ttf para generar los glifos")
    ap.add_argument("--log-every", type=float, default=2.0, help="segundos entre líneas del log (0 = sin log)")
    args = ap.parse_args()
    st = load_config()
    for k in ("color", "charset", "fps", "engine"):
        v = getattr(args, k)
        if v is not None:
            st[k] = v
    url = normalize_url(args.url) if args.url else st["url"]

    backend_choices()
    print("Compilando codificador (solo la primera vez tarda)...")
    warmup()
    print("Arrancando el navegador...")
    if st["engine"] == "electron":
        try:
            # without a URL on the command line, the tabs of last time
            browser = ElectronBrowser(ELECTRON_PROFILE_DIR, st["electron_exe"] or None,
                                      normalize_url(args.url) if args.url else "", gpu_frames=st["gpu_frames"])
            page = ElectronPageSource(browser)
        except (OSError, RuntimeError) as e:
            print(f"Electron no disponible ({e}); uso Edge")
            st["engine"] = "edge"
    if st["engine"] != "electron":
        browser = Browser(PROFILE_DIR, args.browser)
        page = PageSource(browser)
        page.navigate(url)
    try:
        run(page, st, args)
    finally:
        page.stop()
        browser.close()


class App:
    """Input handling state: what the terminal's keys and mouse do."""

    def __init__(self, page, st):
        self.page = page
        self.st = st
        self.prompt = None     # address being typed (Ctrl+L), or None
        self.panel = False     # settings panel open (Ctrl+G)
        self.sel = 0           # selected row in the panel
        self.layer = None      # overlay currently drawn (for mouse hit tests)
        self.sub_aspect = 1.0
        self.quit = False
        self.need_full = False
        self.full_reason = ""
        self.msg = ""
        self.msg_t = 0.0
        self.buttons = 0
        self.last_click = (0.0, None, 0, 0)  # time, button, x, y
        self.clicks = 0
        self.grid = None
        self.viewport = (1, 1)
        # the settings panel is termrender.ui's (sized 1:1 with the screen: query_pixels at each layout)
        self.ui = UI()
        self.kit = None        # the panel, built the first time it opens
        self.kit_ver = 0       # bumps when the panel drew something new (the overlay must be laid again)

    def flash(self, text):
        self.msg, self.msg_t = text, time.perf_counter()

    def to_page(self, x, y):
        """Terminal cell -> page CSS pixel (center of the cell), or None outside the picture."""
        g = self.grid
        if not g:
            return None
        c, r = x - g["offc"], y - g["offr"]
        if not (0 <= c < g["cols"] and 0 <= r < g["rows"]):
            return None
        vw, vh = self.viewport
        return (c + 0.5) * vw / g["cols"], (r + 0.5) * vh / g["rows"]

    def handle(self, events):
        # coalesce runs of mouse motion: only the last position matters
        evs = []
        for ev in events:
            if ev[0] == "mouse" and ev[1] == "move" and evs and evs[-1][0] == "mouse" and evs[-1][1] == "move":
                evs[-1] = ev
            else:
                evs.append(ev)
        for ev in evs:
            if ev[0] == "report":  # the terminal's cell size in pixels, for the panel's size
                self.ui.handle(ev)
                continue
            if ev[0] in ("mouse", "wheel"):
                self.mouse(ev)
            elif self.prompt is not None:
                self.prompt_key(ev)
            elif self.panel:
                self.panel_key(ev)
            else:
                self.key(ev)

    # ---- overlays
    def overlay_state(self):
        """Everything the overlay drawing depends on (None = no overlay)."""
        if self.prompt is not None:
            return ("address", self.prompt)
        if self.panel:
            self.ui.tick()
            if self.ui.render():
                self.kit_ver += 1
            return ("kit", self.kit_ver)
        if self.msg and time.perf_counter() - self.msg_t < 2.5:
            return ("toast", self.msg)
        return None

    def build_layer(self, state, tw, th):
        if state is None:
            return None
        if state[0] == "address":
            return overlay.address_bar(tw, th, self.sub_aspect, state[1], ADDRESS_HINT)
        if state[0] == "kit":
            return self.ui.overlay  # the same size as the grid's picture (UI.sync at each layout)
        if state[0] == "panel":
            return overlay.settings_panel(tw, th, self.sub_aspect, "Ajustes", list(state[2]), state[1],
                                          PANEL_FOOTER)
        return overlay.toast(tw, th, self.sub_aspect, state[1])

    def panel_items(self):
        st = self.st
        items = []
        for key, label, kind, spec in SETTINGS:
            if kind == "choice":
                value = spec[1].get(st[key], str(st[key]))
            elif kind == "bool":
                value = "sí" if st[key] else "no"
            elif kind == "num":
                fmt = spec[3]
                v = st[key]
                if key == "budget" and not v:
                    value = "sin límite"
                elif fmt == "pct":
                    value = f"{v * 100:.0f}%"
                else:
                    value = fmt.format(v)
            else:
                value = None
            items.append((label, value))
        return items

    def change(self, i, step):
        """step: +1 / -1 for the selected setting; 0 = Enter (toggle, next or action)."""
        key, _label, kind, spec = SETTINGS[i]
        st = self.st
        if kind == "action":
            if step == 0:
                if key == "full":
                    self.need_full = True
                    self.full_reason = "panel"
                    self.flash("redibujado")
                elif key == "save":
                    save_config(st)
                    self.flash("configuración guardada")
                elif key == "quit":
                    self.quit = True
            return
        if kind == "bool":
            st[key] = (0 if st[key] else 1) if key == "hud" else not st[key]
        elif kind == "choice":
            values = spec[0]
            j = values.index(st[key]) if st[key] in values else 0
            st[key] = values[(j + (step or 1)) % len(values)]
        else:
            inc, lo, hi, _fmt = spec
            v = st[key] + inc * (step or 1)
            v = min(hi, max(lo, v))
            st[key] = round(v, 2) if isinstance(inc, float) else int(v)

    # ---- the settings panel (termrender.ui)
    def build_kit(self):
        st = self.st
        self.kst = Settings().update({k: st[k] for k in KIT_FIELDS})
        backend_spec = next(spec for key, _l, _k, spec in SETTINGS if key == "backend")
        values, labels = backend_spec
        x = self.kit_extra = {
            "backend": Select([(v, labels.get(v, v)) for v in values], value=st["backend"]),
            "fps": Stepper(st["fps"], 5, 120, 5, fmt="{:.0f}"),
            "page_width": Stepper(st["page_width"], 320, 3840, 160, fmt="{:.0f} px"),
            "hud": Toggle("", bool(st["hud"])),
        }
        for key, w in x.items():
            w.on("change", lambda _w, v, key=key: st.__setitem__(key, (1 if v else 0) if key == "hud" else v))
        redraw, save, quit_ = Button("Redibujar"), Button("Guardar"), Button("Salir", kind="danger")
        redraw.on("click", lambda _w: self.change_action("full"))
        save.on("click", lambda _w: self.change_action("save"))
        quit_.on("click", lambda _w: self.change_action("quit"))
        self.kit = settings_panel(self.kst, fields=KIT_FIELDS, footer=KIT_FOOTER, extra=[
            ("Motor", x["backend"]), ("FPS máximos", x["fps"]), ("Ancho de página (zoom)", x["page_width"]),
            ("Barra inferior", x["hud"]), Row(redraw, save, quit_, spacing=0.5)])
        self.kit.on("change", lambda _w, name, value: st.__setitem__(name, value))
        self.kit.on("close", lambda _w: self.close_panel())

    def change_action(self, key):
        i = next(i for i, row in enumerate(SETTINGS) if row[0] == key)
        self.change(i, 0)
        if key in ("full", "save"):  # the old toast is under the panel: say it in the kit's own
            self.ui.toast(self.msg)

    def open_panel(self):
        if self.kit is None:
            self.build_kit()
        else:  # bring the controls up to date: keys may have changed st meanwhile
            self.kst.update({k: self.st[k] for k in KIT_FIELDS})
            self.kit.sync()
            for key, w in self.kit_extra.items():
                v = bool(self.st[key]) if key == "hud" else self.st[key]
                if w.value != v:
                    if isinstance(w, Toggle):
                        w.value = v
                    else:
                        w._value = v
                        w.invalidate()
        self.panel = True
        self.ui.show(self.kit, anchor="center")

    def close_panel(self):
        self.panel = False
        if self.kit is not None:
            self.ui.hide(self.kit)

    def kit_event(self, ev):
        if ev[0] == "ctrl" and ev[1] in ("g", "q"):
            if ev[1] == "q":
                self.quit = True
            self.close_panel()
            return
        if ev[0] == "key" and ev[1] == "Escape" and not any(sl.popup for sl in self.ui.slots):
            self.close_panel()
            return
        used = self.ui.handle(ev)
        if not used and ev[0] == "mouse" and ev[1] == "press":
            self.close_panel()  # a click outside the panel closes it, as before

    def panel_key(self, ev):
        if self.kit is not None:
            self.kit_event(ev)
            return
        if ev[0] == "paste":
            return
        kind, val, mods = ev
        n = len(SETTINGS)
        if kind == "key":
            if val == "ArrowUp":
                self.sel = (self.sel - 1) % n
            elif val == "ArrowDown":
                self.sel = (self.sel + 1) % n
            elif val == "ArrowLeft":
                self.change(self.sel, -1)
            elif val == "ArrowRight":
                self.change(self.sel, 1)
            elif val == "Enter":
                self.change(self.sel, 0)
            elif val in ("Escape", "Tab"):
                self.panel = False
            elif val == "Home":
                self.sel = 0
            elif val == "End":
                self.sel = n - 1
        elif kind == "ctrl" and val in ("g", "q"):
            if val == "q":
                self.quit = True
            self.panel = False
        elif kind == "text":
            if val == " ":
                self.change(self.sel, 0)
            else:
                self.setting(val)  # the old one-letter shortcuts still work here

    def hit_row(self, x, y):
        """Terminal cell -> (row index or None, inside the card) for the open panel."""
        g, layer = self.grid, self.layer
        if not g or not layer or not layer.rows:
            return None, False
        c, r = x - g["offc"], y - g["offr"]
        cx = (c + 0.5) * g["target"][0] / g["cols"]
        cy = (r + 0.5) * g["target"][1] / g["rows"] * self.sub_aspect
        for y0, y1, x0, x1, i in layer.rows:
            if x0 <= cx <= x1 and y0 <= cy < y1:
                return i, True
        y0, y1, x0, x1, _ = layer.rows[0]
        rh = y1 - y0
        inside = x0 <= cx <= x1 and y0 - rh * 2 <= cy <= layer.rows[-1][1] + rh * 1.5
        return None, inside

    def panel_mouse(self, ev):
        if ev[0] == "wheel":
            _, dx, dy, x, y, _m = ev
            i, _ = self.hit_row(x, y)
            if i is not None:
                self.sel = i
                self.change(i, -dy or dx)
            return
        _, kind, button, x, y, _m = ev
        if kind != "press":
            return
        i, inside = self.hit_row(x, y)
        if i is None:
            if not inside:
                self.panel = False  # click outside the card closes it
            return
        toggle = SETTINGS[i][2] in ("bool", "action")
        if i != self.sel:
            self.sel = i
            if not toggle:
                return  # first click selects a value row, the next ones change it
        self.change(i, 0 if toggle else (-1 if button == "right" else 1))

    def mouse(self, ev):
        if self.panel:
            self.kit_event(ev)
            return
        if self.prompt is not None and ev[0] == "mouse" and ev[1] == "press":
            self.prompt = None
        if ev[0] == "wheel":
            _, dx, dy, x, y, mods = ev
            p = self.to_page(x, y)
            if p:
                self.page.mouse("mouseWheel", p[0], p[1], mods=mods, dx=dx * 120, dy=dy * 120)
            return
        _, kind, button, x, y, mods = ev
        p = self.to_page(x, y)
        if p is None:
            if kind == "release" and self.buttons:  # let go outside: still release
                self.buttons = 0
            return
        if kind == "press":
            t, lb, lx, ly = self.last_click
            now = time.perf_counter()
            same = lb == button and abs(lx - x) <= 1 and abs(ly - y) <= 1 and now - t < 0.5
            self.clicks = self.clicks + 1 if same else 1
            self.last_click = (now, button, x, y)
            self.buttons |= BUTTON_BIT.get(button, 0)
            self.page.mouse("mousePressed", p[0], p[1], button, self.buttons, self.clicks, mods)
        elif kind == "release":
            # SGR reports which button was released
            self.buttons &= ~BUTTON_BIT.get(button, 0)
            self.page.mouse("mouseReleased", p[0], p[1], button, self.buttons, self.clicks or 1, mods)
        else:
            held = button if self.buttons else "none"
            self.page.mouse("mouseMoved", p[0], p[1], held, self.buttons, 0, mods)

    def key(self, ev):
        page = self.page
        if ev[0] == "paste":
            page.insert_text(ev[1])
            return
        kind, val, mods = ev
        if kind == "ctrl":
            if val == "l":
                self.prompt = page.url
                return
            if val == "q":
                self.quit = True
                return
            if val == "g":
                self.open_panel()
                return
            if hasattr(page, "ui_command") and val in ("o", "t", "w"):
                page.ui_command({"o": "panel", "t": "newtab", "w": "closetab"}[val])
                return
            up = val.upper()
            page.key(val, "Key" + up if up.isalpha() else "", ord(up), "", mods)
            return
        if kind == "key":
            if val in ("ArrowLeft", "ArrowRight") and mods == ALT:
                page.back() if val == "ArrowLeft" else page.forward()
                return
            if val == "F5" and not mods:
                page.reload()
                return
            if val in ("PageDown", "PageUp") and mods == CTRL and hasattr(page, "ui_command"):
                page.ui_command("nexttab" if val == "PageDown" else "prevtab")
                return
            k = SPECIAL.get(val)
            if k:
                text = "\r" if val == "Enter" and not mods & (CTRL | ALT) else ""
                page.key(k[0], k[1], k[2], text, mods)
            return
        if kind == "text":
            key, code, vk = char_key(val)
            if mods & ALT:
                page.key(key, code, vk, "", mods)
            else:
                shift = SHIFT if val != val.lower() else 0
                page.key(key, code, vk, val, mods | shift)

    def prompt_key(self, ev):
        if ev[0] == "paste":
            self.prompt += ev[1].replace("\n", " ")
            return
        kind, val, mods = ev
        if kind == "text":
            self.prompt += val
        elif kind == "key" and val == "Backspace":
            self.prompt = "" if mods & CTRL else self.prompt[:-1]
        elif kind == "ctrl" and val == "u":
            self.prompt = ""
        elif kind == "key" and val == "Enter":
            url = normalize_url(self.prompt)
            self.prompt = None
            if url:
                self.page.navigate(url)
                self.st["url"] = url
        elif kind == "key" and val == "Escape" or kind == "ctrl" and val in ("l", "c"):
            self.prompt = None

    def setting(self, ch):
        st = self.st
        if ch == "q":
            self.quit = True
        elif ch == "m":
            st["color"] = COLOR_MODES[(COLOR_MODES.index(st["color"]) + 1) % 3]
        elif ch == "c":
            st["charset"] = CHARSETS[(CHARSETS.index(st["charset"]) + 1) % len(CHARSETS)]
        elif ch == "d":
            st["dual"] = not st["dual"]
        elif ch in ("+", "="):
            st["quant"] = min(8, st["quant"] + 1)
        elif ch == "-":
            st["quant"] = max(2, st["quant"] - 1)
        elif ch == "]":
            st["thr"] = min(64, st["thr"] + 2)
        elif ch == "[":
            st["thr"] = max(0, st["thr"] - 2)
        elif ch == ".":
            st["fps"] = min(120, st["fps"] + 5)
        elif ch == ",":
            st["fps"] = max(5, st["fps"] - 5)
        elif ch == "W":
            st["page_width"] = min(3840, st["page_width"] + 160)
        elif ch == "w":
            st["page_width"] = max(320, st["page_width"] - 160)
        elif ch == "R":
            st["scale"] = round(min(1.0, st["scale"] + 0.1), 2)
        elif ch == "r":
            st["scale"] = round(max(0.1, st["scale"] - 0.1), 2)
        elif ch == "A":
            st["cell_aspect"] = round(st["cell_aspect"] + 0.05, 2)
        elif ch == "a":
            st["cell_aspect"] = round(max(0.5, st["cell_aspect"] - 0.05), 2)
        elif ch == "B":
            st["budget"] = min(5000, st["budget"] + 100)
        elif ch == "b":
            st["budget"] = max(0, st["budget"] - 100)
        elif ch == "l":
            st["levels"] = not st["levels"]
        elif ch == "x":
            st["dither"] = not st["dither"]
        elif ch == "f":
            self.need_full = True
            self.full_reason = "tecla f"
        elif ch == "h":
            st["hud"] = (st["hud"] + 1) % 3
        elif ch == "s":
            save_config(st)
            self.flash("configuración guardada")


def run(page, st, args):
    app = App(page, st)
    stats = Stats()
    # the machine too: total CPU and clock, each card's 3D, Electron and the terminal, our threads
    system = SysStats(watch=("electron.exe", "fastterm.exe", "fastterm-new.exe", "fastterm-next.exe", "fastterm-spans.exe",
                                "WindowsTerminal.exe", "OpenConsole.exe"), threads=True)
    system.pids["termbrowser"] = os.getpid()
    gil = GilProbe()  # how late a 1 ms sleeper wakes up = how long threads wait for the GIL
    page.system = system
    page.gil = gil
    log = RunLog(os.path.join(HERE, "logs"), args.log_every) if args.log_every > 0 else None
    if log:
        log.event("start", url=page.url, cfg=dict(st))
    settings = Settings(fit="stretch").update(st)
    renderer = Renderer(80, 24, settings=settings, font=args.font, backend="cpu")
    wake = threading.Event()  # set by the frame reader and the input reader: the main loop sleeps on it
    page.wake = wake
    tin = TermInput(wake=wake)
    start = time.perf_counter()
    cpu0 = time.process_time()
    try:
        # mouse: buttons + motion (1003) in SGR format (1006), bracketed paste
        with Terminal() as out:
            out.write(b"\x1b[?1003h\x1b[?1006h\x1b[?2004h")
            try:
                with Stream(renderer, out, fps=st["fps"]) as stream:
                    loop(page, st, app, stats, log, stream, out, tin)
            except KeyboardInterrupt:
                pass
            finally:
                out.write(b"\x1b[?2004l\x1b[?1006l\x1b[?1003l")
    finally:
        tin.restore()
        system.stop()
        gil.stop()
        if log:
            log.event("end", elapsed=round(time.perf_counter() - start, 1), cpu_s=round(time.process_time() - cpu0, 1))
            log.close()


def backend_choices():
    """auto, one entry per card ("gpu:<name>"), cpu; for the panel (as in TermScreen)."""
    values, labels = ["auto"], {"auto": "automático", "gpu": "GPU", "cpu": "CPU"}
    try:
        from termrender.gpu import adapters
        for name in adapters():
            key = "gpu:" + name
            values.append(key)
            labels[key] = name.replace("(R)", "").replace("NVIDIA GeForce ", "").replace(" Laptop GPU", "").strip()
    except Exception:  # no Direct3D: auto and cpu only
        pass
    values += ["gpu", "cpu"]  # "gpu" = the library's choice (a saved config may say it)
    for i, row in enumerate(SETTINGS):
        if row[0] == "backend":
            SETTINGS[i] = (row[0], row[1], row[2], (tuple(values), labels))


# one frame's trip: (stage, from, to) over the times each step writes in its trace
TRIP = (("electron", "paint", "ready"),   # Electron: copy out of Chromium (crop/toBitmap)
        ("socket", "ready", "rx1"),       # to Python: queue in Electron + transfer + our reader being late
        ("receive", "rx1", "pub"),        # patch the canvas + copy (decode_ms)
        ("wait_main", "pub", "pick"),     # until the main loop takes it (its pace, the GIL)
        ("compose", "pick", "push"),      # handle / our overlay (compose_ms has the parts)
        ("wait_convert", "push", "c0"),   # until the converting thread takes it (pace, frames in flight)
        ("convert", "c0", "c1"),          # scaling + cells (conv_ms: scale, convert, gpu_up/wait/unpack)
        ("wait_encode", "c1", "e0"),
        ("encode", "e0", "e1"),           # cells -> text (enc_ms: compare, ansi)
        ("wait_write", "e1", "w0"),       # queue of the terminal writer
        ("write", "w0", "w1"),            # os.write until the terminal took it all
        ("total", "paint", "w1"))


def trip_summary(traces, stats, page):
    """Avg / p50 / p95 ms per stage of the frames written since the last call, plus the parts."""
    done = []
    while traces:
        done.append(traces.popleft())
    out = {"frames_written": len(done), "frames_pushed": stats.pushed,
           "clock_offset_ms": getattr(page, "clock_offset_ms", None)}
    stats.pushed = 0
    if not done:
        return out

    def summ(vals):
        vals = sorted(vals)
        n = len(vals)
        return {"avg": round(sum(vals) / n, 2), "p50": round(vals[n // 2], 2), "p95": round(vals[min(n - 1, int(n * 0.95))], 2)}

    for name, a, b in TRIP:
        vals = [(t[b] - t[a]) * 1000 for t in done if a in t and b in t]
        if vals:
            out[name] = summ(vals)
    # CPU of the stage's own Python thread vs its wall time: the gap is waiting (the GIL, or the CPU
    # busy with others); numba's parallel work runs on its own threads and is not in it. Windows
    # counts thread CPU in scheduler ticks (~15.6 ms): only averages over many frames mean something.
    cpu = {}
    for name, key in (("receive", "receive_cpu"), ("compose", "compose_cpu"), ("convert", "convert_cpu"),
                      ("encode", "encode_cpu"), ("write", "write_cpu")):
        vals = [t[key] for t in done if key in t]
        if vals and name in out:
            c = sum(vals) / len(vals)
            cpu[name] = {"wall": out[name]["avg"], "cpu": round(c, 2), "gap": round(out[name]["avg"] - c, 2)}
    out["thread_cpu_ms"] = cpu
    for part in ("compose_ms", "conv_ms", "enc_ms"):
        keys = {k for t in done for k in t.get(part, {})}
        out[part] = {k: round(sum(t.get(part, {}).get(k, 0.0) for t in done) / len(done), 2) for k in sorted(keys)}
    out["gpu_blocks"] = round(sum(bool(t.get("gpu_blocks")) for t in done) / len(done), 2)  # frames that used them
    out["converted"] = round(sum(t.get("converted", 0.0) for t in done) / len(done), 3)
    out["changed"] = round(sum(t.get("changed", 0.0) for t in done) / len(done), 3)
    out["kb"] = round(sum(t.get("bytes", 0) for t in done) / len(done) / 1024)
    out["rx_kb"] = round(sum(t.get("rx_kb", 0) for t in done) / len(done))
    return out


def pace(stream, page, st):
    """One pacing, not two: Electron paints at the FPS setting and Stream converts each frame when it comes
    (its own cap at twice that is only a guard). Pacing both at the same rate held each frame for Stream's
    next tick: ~4-8 ms of latency. Edge (CDP) has no frame rate of its own: Stream paces it."""
    if hasattr(page, "frame_rate"):
        page.frame_rate(st["fps"])
        stream.fps = min(240, st["fps"] * 2)
    else:
        stream.fps = st["fps"]


def use_backend(stream, st, app):
    """What the setting says ("gpu:<name>" = that card); without a GPU, the CPU."""
    name = st["backend"]
    if name == "auto" and st.get("gpu_frames") and st.get("engine") == "electron":
        # Electron renders on the high-performance card and hands its frames over as textures there:
        # converting on the same card keeps them on it (the first in adapters() is the one with most memory)
        os.environ["TERMRENDER_GPU"] = "0"
        name = "gpu"
    elif name.startswith("gpu:"):
        os.environ["TERMRENDER_GPU"] = name[4:]  # the library reads it when it opens the card
        name = "gpu"
    else:
        os.environ.pop("TERMRENDER_GPU", None)
    try:
        with stream.lock:
            stream.renderer.use_backend(name)
    except OSError as e:
        st["backend"] = "cpu"
        with stream.lock:
            stream.renderer.use_backend("cpu")
        app.flash(f"sin GPU: {e}")


def loop(page, st, app, stats, log, stream, out, tin):
    renderer = stream.renderer
    wake = tin.wake  # the same Event the frame reader sets (page.wake)
    pace(stream, page, st)
    drawn = queue.SimpleQueue()  # stats of the frames, from the encoding thread
    stream.on_frame = drawn.put
    use_backend(stream, st, app)
    applied = dict(st)
    last_src_frames = 0
    need_layout = True
    need_full = False
    full_reason = "inicio"
    last_seq = -1
    term = (0, 0)
    term_check = 0.0
    hud_t = 0.0
    hud_dirty = True
    grid = None
    shown_state = None
    shown_kit = None  # the kit's panel state given to the renderer (it lays it on the card)

    while not app.quit:
        evs = tin.events()
        if evs:
            app.handle(evs)
            hud_dirty = True
        if app.need_full:
            app.need_full = False
            need_full = True
            full_reason = app.full_reason
            page.repaint()
        if page.closed:
            break
        if stream.error:
            raise stream.error

        # ---- settings changed
        if st != applied:
            old, applied = applied, dict(st)
            hud_dirty = True
            changed = {k: st[k] for k in st if st[k] != old.get(k)}
            if log and set(changed) - {"url"}:
                log.event("change", changed=changed)
            with stream.lock:
                renderer.settings.update(st)
            pace(stream, page, st)
            if "backend" in changed:
                use_backend(stream, st, app)
                applied = dict(st)
            if set(changed) & {"charset", "dual", "color", "scale", "cell_aspect", "page_width", "hud", "backend"}:
                need_layout = True
            stream.refresh()

        now = time.perf_counter()
        if now >= term_check:
            term_check = now + 0.25
            ts = out.size()
            if ts != term:
                term = ts
                need_layout = True
                out.write(b"\x1b[0m\x1b[2J")

        if need_layout:
            need_layout = False
            hud_dirty = True
            stream.resize(term[0], max(1, term[1] - (1 if st["hud"] else 0)))
            with stream.lock:
                tw, th = renderer.target(*(page.src_size() or (1, 1)))
                cols, rows, top, left = renderer.grid
                sample = renderer.backend.sample
            vw = int(st["page_width"])
            vh = max(100, round(vw * rows * st["cell_aspect"] / cols))
            grid = {"rows": rows, "cols": cols, "offr": top, "offc": left, "target": (tw, th)}
            app.grid = grid
            app.viewport = (vw, vh)
            app.sub_aspect = st["cell_aspect"] * sample[0] / sample[1]
            with stream.lock:
                app.ui.sync(renderer)
            UI.query_pixels(out)  # its answer comes as an input event: the panel is sized 1:1 with the screen
            page.set_viewport(vw, vh)
            shown_state = "new grid"  # the overlay is drawn at the new size
            if log:
                log.event("layout", term=term, grid=(cols, rows), viewport=(vw, vh), sample=sample, target=(tw, th),
                          backend=renderer.backend.name, gpu=getattr(renderer.backend, "adapter", ""))

        # ---- the page (and our interface over it) -> library
        if page.dialog:
            app.flash(page.dialog)
            page.dialog = ""
        ostate = app.overlay_state()
        # the settings panel (termrender.ui) is laid by the renderer while scaling, on the card: the page keeps
        # coming as a texture and never comes down to the CPU. Only the old overlays (address bar, toasts) still
        # take the CPU path below.
        kit_on = ostate is not None and ostate[0] == "kit"
        if kit_on and ostate != shown_kit:
            renderer.set_overlay(app.ui.layer())  # a copy of the panel's box: uploaded once, when it changed
            shown_kit = ostate
            stream.refresh()  # a still page: the last frame again, now with the panel
        elif not kit_on and shown_kit is not None:
            renderer.set_overlay(None)
            shown_kit = None
            stream.refresh()
        if kit_on:
            ostate = None
        overlay_dirty = ostate != shown_state
        if need_full:
            need_full = False
            renderer.invalidate()
            stream.refresh()
            if log:
                log.event("full", reason=full_reason)
        # the page as Electron composed it (tabs, SideViewer handle and panel included), or Edge's
        # every new frame goes on at once: the Stream keeps the pace (and drops what it cannot draw)
        if page.full is not None and (page.full_seq != last_seq or overlay_dirty):
            t_pick, tt_pick = time.perf_counter(), time.thread_time()
            with page.lock:
                frame, seq, t_src = page.full, page.full_seq, page.full_t
                trace = getattr(page, "full_trace", None)
                shared = getattr(frame, "is_shared_texture", False)
                if shared:
                    frame.pushed = True  # ours now: the source must not give it back
            # a frame of the page drawn for the first time: its trip is measured stage by stage
            trace = dict(trace, pick=t_pick, compose_ms={}) if trace and seq != last_seq else None
            fresh = seq != last_seq
            last_seq = seq
            lap = [t_pick]

            def mark(name):
                t = time.perf_counter()
                if trace is not None:
                    trace["compose_ms"][name] = trace["compose_ms"].get(name, 0.0) + (t - lap[0]) * 1000
                lap[0] = t
            if overlay_dirty:
                shown_state = ostate
                app.layer = app.build_layer(ostate, *grid["target"])
                t_src = now
            fmt = getattr(page, "fmt", "rgb")
            if app.layer is not None:
                # our own overlay (settings panel, address bar, toast) is drawn on the CPU at the final size so
                # that its letters are sharp: only while it is shown, the page comes down and goes to that size
                if shared:
                    try:
                        arr = frame.to_numpy()
                        frame.done()
                        frame = arr
                    except OSError:  # already converted and given back: ask Electron for a fresh one
                        page.repaint()
                        frame = None
                    mark("readback")
                if frame is not None:
                    frame = cv2.resize(frame, grid["target"], interpolation=cv2.INTER_AREA)  # a new array
                    mark("resize")
                    if fmt == "bgra":  # our overlay is drawn in RGB
                        frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2RGB)
                        fmt = "rgb"
                        mark("to_rgb")
                    app.layer.apply(frame)
                    mark("overlay")
            if app.layer is None and shared and not fresh:
                # our panel closed over a still page: that texture was converted and given back already;
                # Electron paints the page again (repaint) and that frame clears the panel
                page.repaint()
                frame = None
            mark("other")
            if trace is not None:
                trace["push"] = time.perf_counter()
                trace["compose_cpu"] = (time.thread_time() - tt_pick) * 1000
                stats.pushed += 1
            if frame is not None:
                stream.push(frame, fmt=fmt, t_src=t_src, copy=False, trace=trace)
        else:
            stats.tick_idle()
            # until a frame or input comes (10 ms at most: the bar, the size of the terminal...)
            wake.wait(0.01)
            wake.clear()

        # ---- what was drawn
        while not drawn.empty():
            s = drawn.get()
            conv = s["scale"] + s["convert"]
            if log:
                log.frame(time.perf_counter(), s["bytes"], s["full"], get=0.0, conv=conv, enc=s["encode"], wait=s["wait"],
                          total=conv + s["encode"] + s["wait"])
            stats.add(conv=conv, enc=s["encode"], write=out.last_ms, bytes=s["bytes"], changed=s["changed"],
                      converted=s["converted"], pending=s["pending"])

        # ---- log
        now = time.perf_counter()
        if log and grid is not None and now - log.t0 >= log.every:
            w_avg, w_max, w_n, l_avg, l_max = out.take_stats()
            log.tick(now, st, {
                "term_write_ms": {"avg": round(w_avg, 2), "max": round(w_max, 2), "n": w_n},
                "latency_ms": {"avg": round(l_avg, 1), "max": round(l_max, 1)},
                "grid": [grid["cols"], grid["rows"]], "term": list(term), "viewport": list(app.viewport),
                "src_fps": round((page.src_frames - last_src_frames) / (now - log.t0), 1),
                "backend": renderer.backend.name,
                "decode_ms": round(page.decode_ms, 1), "jpeg_kb": round(page.jpeg_kb),
                "changed_pct": round(stats.get("changed") * 100, 1),
                "pending_pct": round(stats.get("pending") * 100, 1),
                "url": page.url,
                "system": getattr(page, "system", None) and page.system.latest(),
                # where the time goes, frame by frame from Electron's paint to the end of the write
                "trip": trip_summary(out.traces, stats, page),
                "gil_wait": page.gil.take() if getattr(page, "gil", None) else None,
            })
            last_src_frames = page.src_frames

        # ---- bottom bar
        if st["hud"] and grid is not None and (hud_dirty or now - hud_t >= 0.5):
            if out.pending > 1:  # never queue the bar behind a slow frame
                hud_dirty = True
                continue
            hud_t = now
            hud_dirty = False
            if app.msg and now - app.msg_t > 3:
                app.msg = ""
            if app.prompt is not None:
                text = " Dirección: " + app.prompt + "█"
                text = text[-(term[0] - 1):]
            elif app.panel:
                text = " Ajustes: flechas elegir y cambiar, Enter activar, Esc cerrar"
            else:
                kb = stats.get("bytes") / 1024
                tabs = getattr(page, "tab_count", 0)
                info = (f" {'cargando | ' if page.loading else ''}{page.title or page.url}"
                        f"{f' [{tabs} pestañas]' if tabs > 1 else ''} | "
                        f"{stats.fps:4.1f}/{st['fps']} fps {kb:5.0f} KB/f {kb * stats.fps / 1024:4.1f} MB/s | "
                        f"{renderer.backend.name} {COLOR_LABEL[st['color']]} {CHARSET_LABEL[st['charset']]}"
                        f"{' 2col' if st['dual'] and st['color'] != 'mono' else ''} "
                        f"{grid['cols']}x{grid['rows']} pág {app.viewport[0]}px | ")
                text = info + (app.msg or (TAB_HINTS if hasattr(page, "ui_command") else HINTS))
            text = clean_text(text)[: max(0, term[0] - 1)]  # titles, URLs, alerts come from the web
            out.write(f"\x1b[{term[1]};1H\x1b[0m\x1b[7m\x1b[2K{text}\x1b[0m".encode("utf-8"))


if __name__ == "__main__":
    main()
