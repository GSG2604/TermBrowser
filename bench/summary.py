"""Summary of a TermBrowser run log by stress.html mode (the #mode in the URL): frames from Electron and
drawn, text per frame, latency and where it goes, CPU. Only the standard library.

    python bench\\summary.py              (the newest log in logs\\)
    python bench\\summary.py logs\\X.jsonl
"""
import glob
import json
import os
import statistics as S
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STAGES = ("electron", "socket", "receive", "wait_main", "compose", "wait_convert", "convert", "wait_encode", "encode",
          "wait_write", "write", "total")


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else max(glob.glob(os.path.join(HERE, "..", "logs", "*.jsonl")),
                                                     key=os.path.getmtime)
    by = {}
    grid = None
    for line in open(path, encoding="utf-8"):
        e = json.loads(line)
        if e.get("ev") != "stats":
            continue
        tr = e.get("trip") or {}
        url = e.get("url", "")
        if "stress.html" not in url or not tr.get("frames_written"):
            continue
        mode = url.split("#", 1)[1] if "#" in url else "noise"
        by.setdefault(mode, []).append(e)
        grid = e["grid"]
    print(f"{os.path.basename(path)}  rejilla {grid}  (tramos de 2 s por modo; medias)\n")
    head = f"{'modo':8} {'tramos':>6} {'llegan':>6} {'dibuja':>6} {'MB/fr':>6} {'lat':>6} {'p95':>6}  " + \
        " ".join(f"{s[:7]:>7}" for s in STAGES[:-1]) + \
        f"  {'cmp':>5} {'ansi':>5} {'blk':>4} {'conv%':>5} {'env%':>5}  {'CPU%':>5} {'electr':>6} {'tb':>5} {'term':>5}"
    print(head)
    for mode, v in by.items():
        def avg(fn):
            vals = [fn(x) for x in v]
            return S.mean(vals) if vals else 0.0
        sysp = lambda x, k: (x.get("system") or {}).get("procs_pct_of_core", {}).get(k, 0)  # noqa: E731
        term = lambda x: max(sysp(x, "fastterm.exe"), sysp(x, "fastterm-new.exe"), sysp(x, "fastterm-next.exe"),  # noqa: E731
                             sysp(x, "WindowsTerminal.exe"))
        row = f"{mode:8} {len(v):6d} {avg(lambda x: x['src_fps']):6.1f} {avg(lambda x: x['fps']):6.1f} " \
              f"{avg(lambda x: x['trip']['kb']) / 1024:6.2f} {avg(lambda x: x['trip']['total']['avg']):6.1f} " \
              f"{avg(lambda x: x['trip']['total']['p95']):6.1f}  " + \
              " ".join(f"{avg(lambda x, s=s: x['trip'].get(s, {}).get('avg', 0)):7.1f}" for s in STAGES[:-1]) + \
              f"  {avg(lambda x: x['trip'].get('enc_ms', {}).get('compare', 0)):5.1f}" \
              f" {avg(lambda x: x['trip'].get('enc_ms', {}).get('ansi', 0)):5.1f}" \
              f" {avg(lambda x: x['trip'].get('gpu_blocks', 0)):4.2f}" \
              f" {avg(lambda x: x['trip'].get('converted', 0)) * 100:5.1f}" \
              f" {avg(lambda x: x['trip'].get('changed', 0)) * 100:5.1f}" \
              f"  {avg(lambda x: (x.get('system') or {}).get('cpu_pct', 0)):5.0f} " \
              f"{avg(lambda x: sysp(x, 'electron.exe')):6.0f} {avg(lambda x: sysp(x, 'termbrowser')):5.0f} " \
              f"{avg(term):5.0f}"
        print(row)
    print("\nllegan/dibuja: frames por segundo de Electron y escritos; lat: de pintado a fin de escritura (ms);")
    print("cmp/ansi: partes de encode (comparar celdas / generar el texto); blk: parte de frames que usaron los tramos")
    print("de la gráfica; conv%/env%: celdas convertidas de nuevo / enviadas; CPU%: total de la máquina;")
    print("electr/tb/term: % de un núcleo de Electron, TermBrowser y la terminal.")


if __name__ == "__main__":
    main()
