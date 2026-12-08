"""Whole-machine resources, sampled on a thread of its own (some counters take tens of ms to read):
total CPU, CPU clock and its limit (throttling), memory, power (plugged in / battery), GPU 3D use per card,
and the CPU of some processes by name (the game)."""
import ctypes
import ctypes.wintypes as wt
import os
import threading
import time

k32 = ctypes.windll.kernel32
pdh = ctypes.windll.pdh
powrprof = ctypes.windll.powrprof


class FILETIME(ctypes.Structure):
    _fields_ = [("lo", wt.DWORD), ("hi", wt.DWORD)]

    def value(self):
        return (self.hi << 32) | self.lo


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD), ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64), ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64), ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64), ("ullAvailExtendedVirtual", ctypes.c_uint64)]


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", wt.DWORD), ("BatteryFullLifeTime", wt.DWORD)]


class PROCESSOR_POWER_INFORMATION(ctypes.Structure):
    _fields_ = [("Number", wt.ULONG), ("MaxMhz", wt.ULONG), ("CurrentMhz", wt.ULONG), ("MhzLimit", wt.ULONG),
                ("MaxIdleState", wt.ULONG), ("CurrentIdleState", wt.ULONG)]


class PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", PDH_FMT_COUNTERVALUE)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260)]


PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2
pdh.PdhGetFormattedCounterArrayW.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                             ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
pdh.PdhGetFormattedCounterArrayW.restype = wt.DWORD
pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
k32.OpenProcess.restype = wt.HANDLE
k32.OpenThread.restype = wt.HANDLE
k32.CreateToolhelp32Snapshot.restype = wt.HANDLE


def _system_times():
    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    return idle.value(), kernel.value() + user.value()  # kernel includes idle


def _cpu_clock():
    n = os.cpu_count() or 1
    arr = (PROCESSOR_POWER_INFORMATION * n)()
    if powrprof.CallNtPowerInformation(11, None, 0, ctypes.byref(arr), ctypes.sizeof(arr)) != 0:
        return None
    cur = [p.CurrentMhz for p in arr]
    return {"mhz_avg": round(sum(cur) / n), "mhz_max_now": max(cur), "mhz_max": arr[0].MaxMhz,
            "mhz_limit": min(p.MhzLimit for p in arr)}


def _pids_by_name(names):
    want = {n.lower() for n in names}
    res = {}
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == wt.HANDLE(-1).value:
        return res
    e = PROCESSENTRY32W()
    e.dwSize = ctypes.sizeof(e)
    ok = k32.Process32FirstW(snap, ctypes.byref(e))
    while ok:
        if e.szExeFile.lower() in want:
            res.setdefault(e.szExeFile, []).append(e.th32ProcessID)
        ok = k32.Process32NextW(snap, ctypes.byref(e))
    k32.CloseHandle(snap)
    return res


def _process_cpu_100ns(pid):
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    c, x, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    ok = k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(x), ctypes.byref(kt), ctypes.byref(ut))
    k32.CloseHandle(h)
    return kt.value() + ut.value() if ok else None


def _thread_cpu_100ns(tid):
    h = k32.OpenThread(0x0800, False, tid)  # THREAD_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    c, x, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    ok = k32.GetThreadTimes(h, ctypes.byref(c), ctypes.byref(x), ctypes.byref(kt), ctypes.byref(ut))
    k32.CloseHandle(h)
    return kt.value() + ut.value() if ok else None


class Gpu:
    """3D engine use per card (Task Manager's "3D"), from the GPU Engine performance counters."""

    def __init__(self):
        self.q = ctypes.c_void_p()
        self.c = ctypes.c_void_p()
        self.ok = (pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.q)) == 0 and
                   pdh.PdhAddEnglishCounterW(self.q, r"\GPU Engine(*engtype_3D)\Utilization Percentage", 0,
                                             ctypes.byref(self.c)) == 0)
        if self.ok:
            pdh.PdhCollectQueryData(self.q)

    def sample(self):
        if not self.ok or pdh.PdhCollectQueryData(self.q) != 0:
            return None
        size, count = wt.DWORD(0), wt.DWORD(0)
        r = pdh.PdhGetFormattedCounterArrayW(self.c, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None)
        if r != PDH_MORE_DATA:
            return {}
        buf = ctypes.create_string_buffer(size.value)
        if pdh.PdhGetFormattedCounterArrayW(self.c, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), buf) != 0:
            return {}
        items = ctypes.cast(buf, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
        per = {}
        for i in range(count.value):
            it = items[i]
            name = it.szName or ""
            # pid_1234_luid_0x00000000_0x0000D1A4_phys_0_eng_0_engtype_3D -> the card's luid
            p = name.find("luid_")
            luid = name[p + 5:p + 26] if p >= 0 else "?"
            per[luid] = per.get(luid, 0.0) + max(0.0, it.FmtValue.doubleValue)
        return {k: round(min(100.0, v), 1) for k, v in per.items()}


class SysStats:
    """latest(): dict with the last sample (empty until the first one)."""

    def __init__(self, watch=("osu!.exe",), every=1.0, threads=False):
        self.watch = watch
        self.threads = threads  # also CPU per thread of this process
        self.pids = {}  # label -> pid, watched as well (our capture process)
        self.every = every
        self._latest = {}
        self._stop = False
        threading.Thread(target=self._run, daemon=True).start()

    def latest(self):
        return self._latest

    def stop(self):
        self._stop = True

    def _run(self):
        try:
            gpu = Gpu()
        except Exception:
            gpu = None
        ncpu = os.cpu_count() or 1
        prev_sys = _system_times()
        prev_proc = {}
        prev_threads, cur_threads = {}, {}
        prev_t = time.perf_counter()
        while not self._stop:
            time.sleep(self.every)
            try:
                now = time.perf_counter()
                dt = now - prev_t
                prev_t = now
                idle, total = _system_times()
                d_idle, d_total = idle - prev_sys[0], total - prev_sys[1]
                prev_sys = (idle, total)
                s = {"cpu_pct": round(100.0 * (1 - d_idle / d_total), 1) if d_total else 0.0}
                clock = _cpu_clock()
                if clock:
                    s.update(clock)
                m = MEMORYSTATUSEX()
                m.dwLength = ctypes.sizeof(m)
                if k32.GlobalMemoryStatusEx(ctypes.byref(m)):
                    s["mem_pct"] = m.dwMemoryLoad
                p = SYSTEM_POWER_STATUS()
                if k32.GetSystemPowerStatus(ctypes.byref(p)):
                    s["ac"] = p.ACLineStatus == 1
                    s["battery_pct"] = p.BatteryLifePercent if p.BatteryLifePercent <= 100 else None
                if gpu:
                    s["gpu3d_pct"] = gpu.sample()
                procs = {}
                cur = {}
                groups = _pids_by_name(self.watch)
                for label, pid in list(self.pids.items()):
                    groups[label] = [pid]
                for name, pids in groups.items():
                    used = 0.0
                    for pid in pids:
                        v = _process_cpu_100ns(pid)
                        if v is None:
                            continue
                        cur[pid] = v
                        if pid in prev_proc:
                            used += (v - prev_proc[pid]) / 1e7 / dt
                    procs[name] = round(used * 100, 1)  # 100 = one core
                prev_proc = cur
                s["procs_pct_of_core"] = procs
                # our own Python threads: one near 100 = that thread (or the GIL it holds) is the limit
                if self.threads:
                    th = {}
                    for t in threading.enumerate():
                        tid = getattr(t, "native_id", None)
                        v = _thread_cpu_100ns(tid) if tid else None
                        if v is None:
                            continue
                        key = ("t", tid)
                        if key in prev_threads:
                            th[t.name] = round(th.get(t.name, 0.0) + (v - prev_threads[key]) / 1e7 / dt * 100, 1)
                        cur_threads[key] = v
                    s["threads_pct_of_core"] = dict(sorted(th.items(), key=lambda kv: -kv[1]))
                prev_threads, cur_threads = cur_threads, {}
                s["ncpu"] = ncpu
                self._latest = s
            except Exception as e:  # never take the viewer down for a counter
                self._latest = {"error": str(e)}
