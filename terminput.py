"""Terminal input: puts the console in VT input mode, reads it on a thread and
parses keys, SGR mouse reports and bracketed paste into events.

Events (tuples):
  ("mouse", kind, button, x, y, mods)   kind: press/release/move; x, y 0-based cells
  ("wheel", dx, dy, x, y, mods)         dx/dy: -1, 0, 1
  ("key", name, mods)                   Enter, Tab, Backspace, Escape, ArrowUp, F5, ...
  ("ctrl", letter, mods)                Ctrl+letter (lower case)
  ("text", str, mods)                   printable text (mods: Alt)
  ("paste", str)
mods are CDP modifier bits: Alt 1, Ctrl 2, Meta 4, Shift 8.
"""
import ctypes
import ctypes.wintypes as wt
import msvcrt
import os
import queue
import threading
import time

# set TERMBROWSER_DEBUG_INPUT=1 to log every raw console input record
DEBUG_PATH = (os.path.join(os.path.dirname(os.path.abspath(__file__)), "input_debug.txt")
              if os.environ.get("TERMBROWSER_DEBUG_INPUT") else None)

KEY_EVENT, MOUSE_EVENT = 0x0001, 0x0002
MOUSE_MOVED, MOUSE_WHEELED, MOUSE_HWHEELED = 0x0001, 0x0004, 0x0008


class _KEY(ctypes.Structure):
    _fields_ = [("bKeyDown", wt.BOOL), ("wRepeatCount", wt.WORD), ("wVirtualKeyCode", wt.WORD),
                ("wVirtualScanCode", wt.WORD), ("uChar", ctypes.c_wchar), ("dwControlKeyState", wt.DWORD)]


class _MOUSE(ctypes.Structure):
    _fields_ = [("dwMousePosition", wt._COORD), ("dwButtonState", wt.DWORD),
                ("dwControlKeyState", wt.DWORD), ("dwEventFlags", wt.DWORD)]


class _EVENT(ctypes.Union):
    _fields_ = [("KeyEvent", _KEY), ("MouseEvent", _MOUSE), ("_pad", ctypes.c_byte * 16)]


class INPUT_RECORD(ctypes.Structure):
    _fields_ = [("EventType", wt.WORD), ("Event", _EVENT)]

ALT, CTRL, META, SHIFT = 1, 2, 4, 8

ENABLE_PROCESSED_INPUT = 0x0001
ENABLE_LINE_INPUT = 0x0002
ENABLE_ECHO_INPUT = 0x0004
ENABLE_WINDOW_INPUT = 0x0008
ENABLE_MOUSE_INPUT = 0x0010
ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080
ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200

CSI_KEYS = {"A": "ArrowUp", "B": "ArrowDown", "C": "ArrowRight", "D": "ArrowLeft", "H": "Home", "F": "End",
            "P": "F1", "Q": "F2", "R": "F3", "S": "F4", "Z": "Tab"}
TILDE_KEYS = {1: "Home", 2: "Insert", 3: "Delete", 4: "End", 5: "PageUp", 6: "PageDown", 7: "Home", 8: "End",
              15: "F5", 17: "F6", 18: "F7", 19: "F8", 20: "F9", 21: "F10", 23: "F11", 24: "F12"}
PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"
ESC_WAIT = 0.03  # a lone ESC is the Escape key if nothing follows within this time


def vt_mods(param):
    """xterm modifier parameter (1 + bits shift 1, alt 2, ctrl 4) -> CDP bits."""
    m = max(0, param - 1)
    return (SHIFT if m & 1 else 0) | (ALT if m & 2 else 0) | (CTRL if m & 4 else 0)


class TermInput:
    def __init__(self, wake=None):
        self.wake = wake  # threading.Event set when something arrives (who waits for input and frames at once)
        k32 = ctypes.windll.kernel32
        self.k32 = k32
        self.hin = k32.GetStdHandle(-10)
        self.old_mode = ctypes.c_uint32()
        self.has_console = bool(k32.GetConsoleMode(self.hin, ctypes.byref(self.old_mode)))
        if self.has_console:
            k32.SetConsoleCP(65001)
            k32.SetConsoleMode(self.hin, ENABLE_VIRTUAL_TERMINAL_INPUT | ENABLE_EXTENDED_FLAGS | ENABLE_MOUSE_INPUT)
            k32.ReadConsoleInputW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                              ctypes.POINTER(ctypes.c_uint32)]
        self.raw = queue.Queue()
        self.buf = ""
        self.buf_t = 0.0
        threading.Thread(target=self._reader, daemon=True).start()

    def _put(self, text):
        self.raw.put(text)
        if self.wake is not None:
            self.wake.set()

    def restore(self):
        if self.has_console:
            self.k32.SetConsoleMode(self.hin, self.old_mode.value)

    def _reader(self):
        if not self.has_console:
            while True:
                self._put(msvcrt.getwch())
        # ReadConsoleInputW instead of getwch: depending on the host, mouse comes
        # either as VT text inside key events or as MOUSE_EVENT records; getwch
        # only sees the first kind. Mouse records are turned into SGR reports.
        recs = (INPUT_RECORD * 64)()
        n = ctypes.c_uint32()
        prev_buttons = 0
        dbg = open(DEBUG_PATH, "a", encoding="utf-8") if DEBUG_PATH else None
        while True:
            if not self.k32.ReadConsoleInputW(self.hin, recs, 64, ctypes.byref(n)):
                time.sleep(0.01)
                continue
            for i in range(n.value):
                r = recs[i]
                if r.EventType == KEY_EVENT:
                    k = r.Event.KeyEvent
                    if dbg:
                        dbg.write(f"key down={k.bKeyDown} vk={k.wVirtualKeyCode} ch={k.uChar!r} st={k.dwControlKeyState:#x}\n")
                    if k.bKeyDown and k.uChar != "\x00":
                        self._put(k.uChar * max(1, k.wRepeatCount))
                elif r.EventType == MOUSE_EVENT:
                    m = r.Event.MouseEvent
                    x, y = m.dwMousePosition.X + 1, m.dwMousePosition.Y + 1
                    st = m.dwControlKeyState
                    mods = (4 if st & 0x0010 else 0) | (8 if st & 0x0003 else 0) | (16 if st & 0x000C else 0)
                    if dbg:
                        dbg.write(f"mouse x={x} y={y} buttons={m.dwButtonState:#x} flags={m.dwEventFlags:#x}\n")
                    if m.dwEventFlags & MOUSE_WHEELED:
                        delta = ctypes.c_int16((m.dwButtonState >> 16) & 0xFFFF).value
                        self._put(f"\x1b[<{(64 if delta > 0 else 65) | mods};{x};{y}M")
                        continue
                    if m.dwEventFlags & MOUSE_HWHEELED:
                        delta = ctypes.c_int16((m.dwButtonState >> 16) & 0xFFFF).value
                        self._put(f"\x1b[<{(67 if delta > 0 else 66) | mods};{x};{y}M")
                        continue
                    b = m.dwButtonState & 0x7
                    changed = b ^ prev_buttons
                    for bit, code in ((1, 0), (4, 1), (2, 2)):  # left, middle, right
                        if changed & bit:
                            self._put(f"\x1b[<{code | mods};{x};{y}{'M' if b & bit else 'm'}")
                    if not changed and m.dwEventFlags & MOUSE_MOVED:
                        held = 0 if b & 1 else 1 if b & 4 else 2 if b & 2 else 3
                        self._put(f"\x1b[<{32 | held | mods};{x};{y}M")
                    prev_buttons = b
            if dbg:
                dbg.flush()

    def events(self):
        """Everything parsed since the last call."""
        got = False
        while True:
            try:
                self.buf += self.raw.get_nowait()
                got = True
            except queue.Empty:
                break
        if got:
            self.buf_t = time.perf_counter()
        out = []
        final = time.perf_counter() - self.buf_t > ESC_WAIT
        while self.buf:
            ev, n = self._parse(self.buf, final)
            if n == 0:
                break
            self.buf = self.buf[n:]
            if ev:
                out.append(ev)
        return out

    def _parse(self, b, final):
        """(event or None, chars consumed); 0 consumed = incomplete, wait for more."""
        c = b[0]
        if c != "\x1b":
            return self._char(c, 0), 1
        if b.startswith(PASTE_START):
            end = b.find(PASTE_END)
            if end < 0:
                return None, 0  # a paste can be long: wait for its end, no timeout
            return ("paste", b[len(PASTE_START):end].replace("\r\n", "\n").replace("\r", "\n")), end + len(PASTE_END)
        if len(b) == 1:
            return (("key", "Escape", 0), 1) if final else (None, 0)
        c2 = b[1]
        if c2 == "[":
            i = 2
            while i < len(b) and not ("\x40" <= b[i] <= "\x7e"):
                i += 1
            if i >= len(b):
                if final:  # broken sequence: drop the ESC
                    return None, 1
                return None, 0
            return self._csi(b[2:i], b[i]), i + 1
        if c2 == "O":
            if len(b) < 3:
                return (None, 0) if not final else (("text", "O", ALT), 2)
            name = CSI_KEYS.get(b[2])
            return (("key", name, 0) if name else None), 3
        if c2 == "\x1b":
            return ("key", "Escape", 0), 1
        ev = self._char(c2, ALT)
        return ev, 2

    def _char(self, c, mods):
        o = ord(c)
        if c in "\r\n":
            return ("key", "Enter", mods)
        if c == "\t":
            return ("key", "Tab", mods)
        if c == "\x7f":
            return ("key", "Backspace", mods)
        if c == "\x08":
            return ("key", "Backspace", mods | CTRL)
        if c == "\x00":
            return ("text", " ", mods | CTRL)
        if 1 <= o <= 26:
            return ("ctrl", chr(o + 96), mods | CTRL)
        if o < 32:
            return ("ctrl", chr(o + 64), mods | CTRL)
        return ("text", c, mods)

    def _csi(self, params, fin):
        if params.startswith("<") and fin in "Mm":
            try:
                b, x, y = (int(v) for v in params[1:].split(";"))
            except ValueError:
                return None
            mods = (SHIFT if b & 4 else 0) | (ALT if b & 8 else 0) | (CTRL if b & 16 else 0)
            x, y = x - 1, y - 1
            if b & 64:
                d = b & 3
                return ("wheel", (-1 if d == 2 else 1 if d == 3 else 0), (-1 if d == 0 else 1 if d == 1 else 0),
                        x, y, mods)
            btn = b & 3
            button = {0: "left", 1: "middle", 2: "right"}.get(btn, "none")
            if b & 32:
                return ("mouse", "move", button, x, y, mods)
            return ("mouse", "press" if fin == "M" else "release", button, x, y, mods)
        nums = []
        for v in params.split(";"):
            try:
                nums.append(int(v))
            except ValueError:
                nums.append(1)
        mods = vt_mods(nums[1]) if len(nums) > 1 else 0
        if fin == "t" and nums and nums[0] in (4, 6) and len(nums) >= 3:
            # replies to CSI 14 t / CSI 16 t: text area / one cell in screen pixels (for termrender.ui's size)
            return ("report", "text_px" if nums[0] == 4 else "cell_px", nums[2], nums[1])
        if fin == "~":
            name = TILDE_KEYS.get(nums[0])
            return ("key", name, mods) if name else None
        if fin == "Z":
            return ("key", "Tab", mods | SHIFT)
        name = CSI_KEYS.get(fin)
        if name:
            return ("key", name, mods)
        return None
