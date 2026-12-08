"""Headless Chromium (Edge or Chrome) driven over the DevTools protocol (CDP).

The page is streamed with Page.startScreencast (a JPEG only when something
changed) and receives mouse and keyboard through Input.dispatch*Event, so it
needs neither a visible window nor the focus.
"""
import base64
import ctypes
import json
import os
import queue
import subprocess
import threading
import time
import urllib.request

import cv2
import numpy as np
import websocket

BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]


_job = None


def kill_with_us():
    """Puts this process in a job that kills everything in it when its last
    handle closes, i.e. when we exit or die in any way (window closed, crash,
    killed). Children inherit the job, so the browser and all its helper
    processes go with us."""
    global _job
    if _job:
        return
    import ctypes.wintypes as wt
    k32 = ctypes.windll.kernel32

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.GetCurrentProcess.restype = wt.HANDLE
    k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    job = k32.CreateJobObjectW(None, None)
    info = EXTENDED()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if job and k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) \
            and k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
        _job = job  # never closed: it closes when this process ends


def kill_leftovers(profile_dir):
    """Browsers still running on our profile (from a run that died before the job existed)."""
    needle = os.path.abspath(profile_dir).replace("'", "''")
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe'\" | "
          f"Where-Object {{ $_.CommandLine -like '*{needle}*' }} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=20)


def find_browser(path=None):
    for p in ([path] if path else []) + BROWSERS:
        if p and os.path.isfile(p):
            return p
    raise FileNotFoundError("No se encontró Edge ni Chrome")


class CDP:
    """Minimal CDP client: send() waits for the answer, events go to handlers."""

    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, suppress_origin=True, enable_multithread=True,
                                              max_size=None,
                                              # it checks byte by byte in Python, holding the GIL: tens of ms per
                                              # frame during which no other thread moved. It is our own browser.
                                              skip_utf8_validation=True)
        self.next_id = 0
        self.lock = threading.Lock()
        self.waiting = {}
        self.handlers = {}
        self.closed = False
        threading.Thread(target=self._recv, daemon=True).start()

    def on(self, method, fn):
        self.handlers[method] = fn

    def _recv(self):
        while True:
            try:
                msg = json.loads(self.ws.recv())
            except Exception:
                self.closed = True
                for q in self.waiting.values():
                    q.put({"error": "closed"})
                return
            if "id" in msg:
                q = self.waiting.pop(msg["id"], None)
                if q:
                    q.put(msg)
            else:
                fn = self.handlers.get(msg.get("method"))
                if fn:
                    try:
                        fn(msg.get("params", {}))
                    except Exception:
                        pass

    def send(self, method, wait=True, timeout=10, **params):
        with self.lock:
            self.next_id += 1
            mid = self.next_id
        q = queue.Queue() if wait else None
        if q:
            self.waiting[mid] = q
        try:
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        except Exception:
            self.closed = True
            return None
        if not q:
            return None
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            self.waiting.pop(mid, None)
            return None
        return msg.get("result")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


class Browser:
    """Launches the browser with its own profile and attaches to its first tab."""

    def __init__(self, profile_dir, exe=None, url="about:blank"):
        self.exe = find_browser(exe)
        os.makedirs(profile_dir, exist_ok=True)
        kill_with_us()
        kill_leftovers(profile_dir)
        port_file = os.path.join(profile_dir, "DevToolsActivePort")
        if os.path.exists(port_file):
            os.remove(port_file)
        self.proc = subprocess.Popen([
            self.exe, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile_dir}",
            "--no-first-run", "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required",
            # present as a normal browser: YouTube stops playback after ~45 s for headless/automated ones
            "--disable-blink-features=AutomationControlled", "--lang=es-ES",
            "--hide-scrollbars", "--window-size=1280,720", url,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t = time.time()
        while not os.path.exists(port_file):
            if time.time() - t > 20 or self.proc.poll() is not None:
                raise RuntimeError("El navegador no arrancó (¿perfil en uso por otra instancia?)")
            time.sleep(0.05)
        time.sleep(0.1)
        port = int(open(port_file).read().split()[0])
        page = None
        t = time.time()
        while page is None and time.time() - t < 10:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
                pages = [x for x in json.load(r) if x.get("type") == "page"]
            page = pages[0] if pages else None
            if page is None:
                time.sleep(0.1)
        if page is None:
            raise RuntimeError("El navegador no tiene ninguna pestaña")
        self.cdp = CDP(page["webSocketDebuggerUrl"])

    def close(self):
        try:
            self.cdp.send("Browser.close", wait=False)
        except Exception:
            pass
        self.cdp.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class PageSource:
    """Same interface the renderer used with the window capture: get(target),
    full_seq, full_t, src_size(), resize_ms, src_frames, closed, stop()."""

    def __init__(self, browser):
        self.b = browser
        self.cdp = browser.cdp
        self.lock = threading.Lock()
        self.full = None
        self.full_seq = 0
        self.full_t = 0.0
        self.small = None
        self.small_seq = -1
        self.small_size = None
        self.target = None
        self.min_dt = 1 / 30
        self.resize_ms = 0.0
        self.decode_ms = 0.0   # base64 + JPEG of the last frame
        self.jpeg_kb = 0.0
        self.src_frames = 0
        self.viewport = None
        self.url = ""
        self.title = ""
        self.loading = False
        self.dialog = ""
        c = self.cdp
        c.on("Page.screencastFrame", self._frame)
        c.on("Page.frameNavigated", self._navigated)
        c.on("Page.loadEventFired", lambda p: self._loaded())
        c.on("Page.frameStartedLoading", lambda p: setattr(self, "loading", True))
        c.on("Page.frameStoppedLoading", lambda p: self._loaded())
        c.on("Page.javascriptDialogOpening", self._dialog)
        c.on("Page.windowOpen", lambda p: self.navigate(p.get("url", "")))
        self._normal_identity()
        c.send("Page.enable")
        c.send("Runtime.enable")
        self._refresh_info()

    def _normal_identity(self):
        """User agent without "Headless", client hints of a normal Edge, Spanish."""
        c = self.cdp
        ver = c.send("Browser.getVersion") or {}
        ua = ver.get("userAgent", "").replace("HeadlessChrome", "Chrome")
        full = ver.get("product", "Edg/0").split("/")[-1]
        major = full.split(".")[0]
        brands = [{"brand": "Microsoft Edge", "version": major}, {"brand": "Chromium", "version": major},
                  {"brand": "Not)A;Brand", "version": "24"}]
        full_list = [{"brand": "Microsoft Edge", "version": full}, {"brand": "Chromium", "version": full},
                     {"brand": "Not)A;Brand", "version": "24.0.0.0"}]
        if ua:
            c.send("Emulation.setUserAgentOverride", userAgent=ua, acceptLanguage="es-ES,es,en",
                   platform="Win32", userAgentMetadata={
                       "brands": brands, "fullVersionList": full_list, "fullVersion": full,
                       "platform": "Windows", "platformVersion": "19.0.0", "architecture": "x86",
                       "model": "", "mobile": False, "bitness": "64", "wow64": False})

    @property
    def closed(self):
        return self.cdp.closed

    # ---- events
    def _frame(self, p):
        self.cdp.send("Page.screencastFrameAck", wait=False, sessionId=p["sessionId"])
        now = time.perf_counter()
        img = cv2.imdecode(np.frombuffer(base64.b64decode(p["data"]), np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return
        rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        self.decode_ms = (time.perf_counter() - now) * 1000
        self.jpeg_kb = len(p["data"]) * 0.75 / 1024
        tgt = self.target
        small = None
        if tgt:
            small = cv2.resize(rgb, tgt, interpolation=cv2.INTER_AREA)
            self.resize_ms = (time.perf_counter() - now) * 1000
        with self.lock:
            self.full_seq += 1
            self.full = rgb
            self.full_t = now
            self.src_frames += 1
            if small is not None:
                self.small, self.small_seq, self.small_size = small, self.full_seq, tgt

    def _navigated(self, p):
        fr = p.get("frame", {})
        if not fr.get("parentId"):
            self.url = fr.get("url", self.url)

    def _loaded(self):
        self.loading = False
        threading.Thread(target=self._refresh_info, daemon=True).start()

    def _dialog(self, p):
        # alert/confirm/prompt would freeze the page: accept them and show the text
        self.dialog = f"{p.get('type')}: {p.get('message', '')}"
        self.cdp.send("Page.handleJavaScriptDialog", wait=False, accept=True)

    def _refresh_info(self):
        r = self.cdp.send("Runtime.evaluate", expression="[location.href, document.title]",
                          returnByValue=True, timeout=3)
        try:
            self.url, self.title = r["result"]["value"]
        except Exception:
            pass

    # ---- frames
    def src_size(self):
        f = self.full
        return None if f is None else (f.shape[1], f.shape[0])

    def get(self, target):
        with self.lock:
            full, fseq = self.full, self.full_seq
            small, sseq, ssize = self.small, self.small_seq, self.small_size
        if full is None:
            return None, 0
        if small is not None and sseq == fseq and ssize == target:
            return small, fseq
        return cv2.resize(full, target, interpolation=cv2.INTER_AREA), fseq

    def set_viewport(self, w, h):
        """Page size in CSS pixels; the screencast restarts at that size."""
        if self.viewport == (w, h):
            return
        self.viewport = (w, h)
        c = self.cdp
        c.send("Page.stopScreencast")
        c.send("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=False,
               screenWidth=max(1920, w), screenHeight=max(1080, h))
        c.send("Page.startScreencast", format="jpeg", quality=85, maxWidth=w, maxHeight=h, everyNthFrame=1)

    def repaint(self):
        """Screencast only sends on change: nudge it for a fresh frame."""
        if self.viewport:
            w, h = self.viewport
            self.viewport = None
            self.set_viewport(w, h)

    # ---- navigation
    def navigate(self, url):
        if not url:
            return
        self.url = url
        self.cdp.send("Page.navigate", wait=False, url=url)

    def back(self):
        self.cdp.send("Runtime.evaluate", wait=False, expression="history.back()")

    def forward(self):
        self.cdp.send("Runtime.evaluate", wait=False, expression="history.forward()")

    def reload(self):
        self.cdp.send("Page.reload", wait=False)

    # ---- input
    def mouse(self, kind, x, y, button="none", buttons=0, clicks=0, mods=0, dx=0, dy=0):
        p = {"type": kind, "x": x, "y": y, "modifiers": mods, "button": button, "buttons": buttons}
        if clicks:
            p["clickCount"] = clicks
        if kind == "mouseWheel":
            p["deltaX"], p["deltaY"] = dx, dy
        self.cdp.send("Input.dispatchMouseEvent", wait=False, **p)

    def key(self, key, code, vk, text="", mods=0):
        base = {"key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
                "modifiers": mods}
        down = dict(base, type="keyDown" if text else "rawKeyDown")
        if text:
            down["text"] = text
            down["unmodifiedText"] = text
        self.cdp.send("Input.dispatchKeyEvent", wait=False, **down)
        self.cdp.send("Input.dispatchKeyEvent", wait=False, **dict(base, type="keyUp"))

    def insert_text(self, text):
        self.cdp.send("Input.insertText", wait=False, text=text)

    def stop(self):
        try:
            self.cdp.send("Page.stopScreencast", timeout=2)
        except Exception:
            pass
