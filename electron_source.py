"""The page drawn by our own Electron (electron/main.cjs) instead of headless Edge.

Electron renders offscreen and sends each paint (only the rectangle that changed) over a local
socket, so frames arrive uncompressed and as soon as they exist: no JPEG screencast to encode and
decode. Input goes back as Electron input events. Same interface as browser.PageSource, so
termbrowser.py does not care which one it has.
"""
import json
import os
import secrets
import socket
import struct
import subprocess
import threading
import time

import ctypes as C

import cv2
import numpy as np

from termrender.shared import SharedTexture

_k32 = C.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.restype = C.c_void_p
_k32.OpenProcess.argtypes = [C.c_uint32, C.c_int, C.c_uint32]
_k32.GetCurrentProcess.restype = C.c_void_p
_k32.DuplicateHandle.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p, C.POINTER(C.c_void_p), C.c_uint32, C.c_int,
                                 C.c_uint32]
PROCESS_DUP_HANDLE, DUPLICATE_SAME_ACCESS = 0x40, 2

from browser import kill_with_us

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(HERE, "electron")
MAX_MESSAGE = 256 * 1024 * 1024  # a whole 8K BGRA frame is ~130 MB: anything bigger is a broken stream
# castlabs Electron (Widevine) installed by "npm install" in electron\; config "electron_exe" overrides it
DEFAULT_EXE = os.path.join(APP_DIR, "node_modules", "electron", "dist", "electron.exe")

ALT, CTRL, META, SHIFT = 1, 2, 4, 8  # CDP modifier bits, as termbrowser.py uses them
MOUSE_TYPE = {"mousePressed": "mouseDown", "mouseReleased": "mouseUp", "mouseMoved": "mouseMove",
              "mouseWheel": "mouseWheel"}


def find_electron(path=None):
    for p in (path, DEFAULT_EXE):
        if p and os.path.isfile(p):
            return p
    raise FileNotFoundError("No se encontró electron.exe: ejecuta 'npm install' en la carpeta electron "
                            "(o pon su ruta en config.json, 'electron_exe')")


def modifiers(mods, buttons=0):
    out = [name for bit, name in ((ALT, "alt"), (CTRL, "control"), (META, "meta"), (SHIFT, "shift")) if mods & bit]
    # a move with a button held must say so, or pages never see a drag
    out += [name for bit, name in ((1, "leftButtonDown"), (2, "rightButtonDown"), (4, "middleButtonDown"))
            if buttons & bit]
    return out


class ElectronBrowser:
    """Starts Electron with its own profile and waits for it to connect back."""

    def __init__(self, profile_dir, exe=None, url="about:blank", gpu_frames=False):
        self.exe = find_electron(exe)
        os.makedirs(profile_dir, exist_ok=True)
        kill_with_us()  # Electron and its helpers die with us
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.token = secrets.token_hex(16)
        self.proc = subprocess.Popen(
            [self.exe, APP_DIR, f"--tb-port={srv.getsockname()[1]}", f"--tb-token={self.token}",
             f"--tb-profile={profile_dir}", f"--tb-url={url}"] + (["--tb-gputex=1"] if gpu_frames else []),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        srv.settimeout(30)
        try:
            self.sock, _ = srv.accept()
        except socket.timeout:
            self.proc.kill()
            raise RuntimeError("Electron no arrancó")
        finally:
            srv.close()
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        self._send_lock = threading.Lock()

    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode("utf-8")
        try:
            with self._send_lock:
                self.sock.sendall(data)
        except OSError:
            pass

    def close(self):
        self.send({"cmd": "quit"})
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        try:
            self.sock.close()
        except OSError:
            pass


class ElectronPageSource:
    """Same interface as browser.PageSource: full (RGB), full_seq, full_t, lock, src_size(), set_viewport(),
    repaint(), navigate/back/forward/reload, mouse(), key(), insert_text(), url, title, loading, dialog."""

    def __init__(self, browser):
        self.b = browser
        self.lock = threading.Lock()
        self.full = None
        self.full_seq = 0
        self.full_t = 0.0
        self.full_trace = None
        self._eproc = None      # Electron's process, to duplicate the handles of its textures  # times of the published frame: paint/ready (Electron), rx0/rx1 (socket), pub
        self.clock_offset_ms = None  # our perf_counter - Electron's clock at hello (~0: same clock)
        self.src_frames = 0
        self.fmt = "bgra"      # full stays in Electron's order: the library takes BGRA as it is
        self.decode_ms = 0.0   # here: patching the changed rectangle + copying the picture
        self.jpeg_kb = 0.0     # here: KB received for the last frame (uncompressed)
        self.resize_ms = 0.0
        self.viewport = None
        self.url = ""
        self.title = ""
        self.loading = False
        self.dialog = ""
        self.closed = False
        self.error = ""
        self._canvas = None    # BGRA, patched in place (only the reader thread touches it)
        self.tab_count = 0
        self.wake = None        # threading.Event to set on every new frame
        self._hello = threading.Event()
        threading.Thread(target=self._reader, daemon=True, name="electron-reader").start()
        if not self._hello.wait(15):
            raise RuntimeError("Electron conectó pero no respondió")

    # ---- socket
    def _recv_exact(self, buf):
        view = memoryview(buf)
        got = 0
        while got < len(buf):
            n = self.b.sock.recv_into(view[got:])
            if not n:
                raise ConnectionError("cerrado")
            got += n

    def _reader(self):
        head = bytearray(5)
        payload = bytearray(4 * 1024 * 1024)
        try:
            while True:
                self._recv_exact(head)
                rx0 = time.perf_counter()
                length, kind = struct.unpack("<IB", head)
                n = length - 1
                if n < 0 or n > MAX_MESSAGE or (kind != ord("J") and not self._hello.is_set()):
                    break  # not Electron (frames before the token was checked) or a broken stream
                if n > len(payload):
                    payload = bytearray(n)
                view = memoryview(payload)[:n]
                self._recv_exact(view)
                if kind == ord("T"):
                    self._texture(view, rx0, time.perf_counter())
                elif kind == ord("F"):
                    self._frame(view, rx0, time.perf_counter())
                elif kind == ord("J"):
                    self._event(json.loads(bytes(view)))
        except (OSError, ConnectionError, ValueError):
            pass
        self.closed = True

    def _event(self, e):
        ev = e.get("ev")
        if ev == "hello":
            if e.get("qpc"):
                self.clock_offset_ms = round((time.perf_counter() - e["qpc"]) * 1000, 2)
            if e.get("token") == self.b.token:
                self._hello.set()
            else:  # someone else connected to our port: not ours
                self.b.sock.close()
        elif ev == "info":
            self.url = e.get("url") or self.url
            self.title = e.get("title") or ""
            self.loading = bool(e.get("loading"))
        elif ev == "tabs":
            self.tab_count = int(e.get("count") or 0)
        elif ev == "dialog":
            self.dialog = e.get("text", "")
        elif ev == "crashed":
            self.dialog = f"la página se cerró ({e.get('reason')})"
            self.repaint()
        elif ev == "error":
            self.error = e.get("text", "")

    def _frame(self, view, rx0=0.0, rx1=0.0):
        t0 = time.perf_counter()
        tt0 = time.thread_time()
        fw, fh, x, y, w, h, t_paint, t_ready = struct.unpack_from("<6i2d", view, 0)
        if self._canvas is None or self._canvas.shape[:2] != (fh, fw):
            self._canvas = np.zeros((fh, fw, 4), np.uint8)
        rect = np.frombuffer(view, np.uint8, w * h * 4, 40).reshape(h, w, 4)
        self._canvas[y:y + h, x:x + w] = rect
        rgb = self._canvas.copy()  # a new array: the old one may be converting (BGRA, no color conversion)
        self.decode_ms = (time.perf_counter() - t0) * 1000
        self.jpeg_kb = w * h * 4 / 1024
        trace = {"paint": t_paint, "ready": t_ready, "rx0": rx0, "rx1": rx1, "pub": time.perf_counter(),
                 "rx_kb": w * h * 4 / 1024, "receive_cpu": (time.thread_time() - tt0) * 1000}
        with self.lock:
            prev = self.full
            if getattr(prev, "is_shared_texture", False) and not prev.pushed:
                prev.done()  # a texture replaced by this bitmap (repaint of a still page): Electron gets it back
            self.full = rgb
            self.full_trace = trace
            self.full_seq += 1
            self.full_t = t0
            self.src_frames += 1
        if self.wake is not None:
            self.wake.set()  # the main loop sleeps until something comes

    def _texture(self, view, rx0, rx1):
        """A frame as a texture on the card: we duplicate Electron's handle into this process and hand on a
        SharedTexture; Electron gets it back (release) once converted, or at once if a newer one replaces
        it before the program took it."""
        t0 = time.perf_counter()
        tt0 = time.thread_time()
        fw, fh, x, y, w, h, t_paint, t_ready, tid, handle = struct.unpack_from("<6i2dIQ", view, 0)
        give_back = lambda tid=tid: self.b.send({"cmd": "release", "id": tid})  # noqa: E731
        if self._eproc is None:
            self._eproc = _k32.OpenProcess(PROCESS_DUP_HANDLE, 0, self.b.proc.pid) or 0
        mine = C.c_void_p()
        if not self._eproc or not _k32.DuplicateHandle(self._eproc, C.c_void_p(handle), _k32.GetCurrentProcess(),
                                                       C.byref(mine), 0, 0, DUPLICATE_SAME_ACCESS):
            give_back()
            return
        tex = SharedTexture(mine.value, fw, fh, on_done=give_back)
        self.decode_ms = (time.perf_counter() - t0) * 1000
        self.jpeg_kb = w * h * 4 / 1024  # the rectangle that changed (the texture is always whole)
        trace = {"paint": t_paint, "ready": t_ready, "rx0": rx0, "rx1": rx1, "pub": time.perf_counter(),
                 "rx_kb": self.jpeg_kb, "receive_cpu": (time.thread_time() - tt0) * 1000}
        with self.lock:
            prev = self.full
            # replaced before the program took it: Electron has it back now
            if getattr(prev, "is_shared_texture", False) and not prev.pushed:
                prev.done()
            self.full = tex
            self.full_trace = trace
            self.full_seq += 1
            self.full_t = t0
            self.src_frames += 1
        if self.wake is not None:
            self.wake.set()  # the main loop sleeps until something comes

    def ui_command(self, name, **kw):
        """panel (open=None toggles), newtab, closetab, nexttab, prevtab."""
        self.b.send({"cmd": name, **{k: v for k, v in kw.items() if v is not None}})

    # ---- frames
    def src_size(self):
        f = self.full
        return None if f is None else (f.shape[1], f.shape[0])

    def get(self, target):
        with self.lock:
            full, seq = self.full, self.full_seq
        if full is None:
            return None, 0
        if getattr(full, "is_shared_texture", False):
            full = full.to_numpy()
        return cv2.cvtColor(cv2.resize(full, target, interpolation=cv2.INTER_AREA), cv2.COLOR_BGRA2RGB), seq

    def set_viewport(self, w, h):
        if self.viewport == (w, h):
            return
        self.viewport = (w, h)
        self.b.send({"cmd": "viewport", "w": int(w), "h": int(h)})

    def repaint(self):
        self.b.send({"cmd": "repaint"})

    def frame_rate(self, fps):
        """Electron paints at most this often: it is the pacing (Stream only caps above it)."""
        self.b.send({"cmd": "fps", "fps": int(fps)})

    # ---- navigation
    def navigate(self, url):
        if url:
            self.url = url
            self.b.send({"cmd": "navigate", "url": url})

    def back(self):
        self.b.send({"cmd": "back"})

    def forward(self):
        self.b.send({"cmd": "forward"})

    def reload(self):
        self.b.send({"cmd": "reload"})

    # ---- input (same arguments as the CDP version)
    def mouse(self, kind, x, y, button="none", buttons=0, clicks=0, mods=0, dx=0, dy=0):
        e = {"type": MOUSE_TYPE.get(kind, "mouseMove"), "x": int(x), "y": int(y),
             "modifiers": modifiers(mods, buttons)}
        if button in ("left", "middle", "right"):
            e["button"] = button
        if clicks:
            e["clickCount"] = int(clicks)
        if kind == "mouseWheel":
            # CDP: positive = down; Electron (Chromium wheel events): positive = up
            e.update(deltaX=-dx, deltaY=-dy, wheelTicksX=-dx / 120, wheelTicksY=-dy / 120, canScroll=True)
        self.b.send({"cmd": "mouse", "event": e})

    def key(self, key, code, vk, text="", mods=0):
        m = modifiers(mods)
        name = key
        self.b.send({"cmd": "key", "event": {"type": "keyDown", "keyCode": name, "modifiers": m}})
        if text:
            self.b.send({"cmd": "key", "event": {"type": "char", "keyCode": text, "modifiers": m}})
        self.b.send({"cmd": "key", "event": {"type": "keyUp", "keyCode": name, "modifiers": m}})

    def insert_text(self, text):
        self.b.send({"cmd": "text", "text": text})

    def stop(self):
        pass
