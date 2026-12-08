"""Run log: one JSON line per interval (config + timings) plus event lines.

Interval lines carry avg and max per stage, so terminal stalls (write spikes)
and frame gaps show up even when averages look fine.
"""
import json
import os
import time

SETTINGS_LOGGED = ("color", "charset", "dual", "fps", "quant", "thr", "tile_thr", "scale",
                   "cell_aspect", "levels", "dither", "contrast", "gamma", "boost", "gap", "budget", "native")


class RunLog:
    def __init__(self, folder, every=2.0):
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, time.strftime("%Y%m%d-%H%M%S") + ".jsonl")
        self.f = open(self.path, "a", encoding="utf-8", buffering=1)
        self.every = every
        self.t_start = time.perf_counter()
        self._reset(self.t_start)

    def _reset(self, now):
        self.t0 = now
        self.n = 0
        self.sum = {}
        self.max = {}
        self.bytes = 0
        self.fulls = 0
        self.last_frame_t = None
        self.max_gap = 0.0

    def _write(self, obj):
        obj = {"t": round(time.perf_counter() - self.t_start, 3), **obj}
        self.f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def event(self, ev, **data):
        self._write({"ev": ev, **data})

    def frame(self, now, nbytes, full, **ms):
        self.n += 1
        self.bytes += nbytes
        self.fulls += 1 if full else 0
        for k, v in ms.items():
            self.sum[k] = self.sum.get(k, 0.0) + v
            if v > self.max.get(k, -1.0):
                self.max[k] = v
        if self.last_frame_t is not None:
            self.max_gap = max(self.max_gap, (now - self.last_frame_t) * 1000)
        self.last_frame_t = now

    def tick(self, now, st, extra):
        if now - self.t0 < self.every:
            return
        dt = now - self.t0
        n = max(1, self.n)
        line = {
            "ev": "stats",
            "fps": round(self.n / dt, 1),
            "fps_target": st["fps"],
            "kb_frame": round(self.bytes / n / 1024, 1),
            "mb_s": round(self.bytes / dt / 1048576, 2),
            "fulls": self.fulls,
            "max_gap_ms": round(self.max_gap, 1),
            "avg_ms": {k: round(v / n, 2) for k, v in self.sum.items()},
            "max_ms": {k: round(v, 2) for k, v in self.max.items()},
            **extra,
            "cfg": {k: st[k] for k in SETTINGS_LOGGED if k in st},
        }
        self._write(line)
        self._reset(now)

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass
