import argparse
import csv
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parent
URLS = {
    "direct": "http://127.0.0.1:18081/status",
    "nginx": "http://127.0.0.1:18080/api/status",
}


def curl_status(url, label):
    """Один запрос через curl, как в get_local: возвращает HTTP-код или 0 при сбое."""
    command = [
        "curl.exe" if os.name == "nt" else "curl",
        "--disable", "--silent", "--noproxy", "*", "--http1.1", "--max-time", "4",
        "--header", f"X-Lab-Step: {label}", "--header", "Connection: close",
        "--output", os.devnull, "--write-out", "%{http_code}", url,
    ]
    try:
        out = subprocess.run(command, capture_output=True, timeout=6).stdout.decode()
        return int(out) if out.isdigit() else 0
    except (OSError, subprocess.SubprocessError):
        return 0


def cpu_seconds(procs):
    total = 0.0
    for p in procs:
        try:
            t = p.cpu_times()
            total += t.user + t.system
        except psutil.Error:
            pass
    return total


def tree(proc):
    try:
        return [proc] + proc.children(recursive=True)
    except psutil.Error:
        return [proc]


def wait_port(port, timeout=10):
    import socket
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"Порт {port} не открылся")


def run_mode(mode, nginx_exe, requests, workers, run_dir):
    logs = run_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    flask = subprocess.Popen(
        [sys.executable, str(ROOT / "flask_service.py"), "--log", str(logs / "origin.jsonl")],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    gateway = None
    try:
        wait_port(18081)
        watched = {"Flask": [psutil.Process(flask.pid)]}
        if mode == "nginx":
            (run_dir / "temp").mkdir(exist_ok=True)
            shutil.copyfile(ROOT / "nginx.conf", run_dir / "nginx.conf")
            cmd = [str(nginx_exe), "-p", "./", "-c", "nginx.conf"]
            subprocess.run(cmd + ["-t"], cwd=run_dir, check=True, timeout=10,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            gateway = subprocess.Popen(cmd, cwd=run_dir)
            wait_port(18080)
            time.sleep(0.3)
        time.sleep(0.5)  # дать процессам успокоиться перед замером

        flask_ps = tree(watched["Flask"][0])
        nginx_ps = tree(psutil.Process(gateway.pid)) if gateway else []
        base_flask, base_nginx = cpu_seconds(flask_ps), cpu_seconds(nginx_ps)

        # Фоновая выборка загрузки CPU каждые 0.25 с
        samples, stop = [], threading.Event()

        def sampler():
            for p in flask_ps + nginx_ps:
                p.cpu_percent(None)
            while not stop.wait(0.25):
                f = sum(p.cpu_percent(None) for p in tree(flask_ps[0]))
                n = sum(p.cpu_percent(None) for p in nginx_ps) if nginx_ps else 0.0
                samples.append((f, n))

        thread = threading.Thread(target=sampler, daemon=True)
        thread.start()
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            codes = list(pool.map(lambda i: curl_status(URLS[mode], f"CPU-{mode}-{i}"), range(requests)))
        wall = time.monotonic() - started
        stop.set()
        thread.join()

        flask_cpu = cpu_seconds(flask_ps) - base_flask
        nginx_cpu = cpu_seconds(nginx_ps) - base_nginx
        reached = sum(1 for _ in (logs / "origin.jsonl").open(encoding="utf-8"))
        return {
            "mode": mode, "requests": requests, "workers": workers,
            "http200": codes.count(200), "http429": codes.count(429),
            "other": sum(c not in (200, 429) for c in codes),
            "reached_flask": reached, "wall_s": wall, "rps": requests / wall,
            "flask_cpu_s": flask_cpu, "nginx_cpu_s": nginx_cpu,
            "flask_cpu_pct": 100 * flask_cpu / wall, "nginx_cpu_pct": 100 * nginx_cpu / wall,
            "flask_peak_pct": max((s[0] for s in samples), default=0.0),
            "nginx_peak_pct": max((s[1] for s in samples), default=0.0),
        }
    finally:
        if gateway:
            subprocess.run([str(nginx_exe), "-p", "./", "-c", "nginx.conf", "-s", "quit"],
                           cwd=run_dir, timeout=8, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                gateway.wait(timeout=8)
            except subprocess.TimeoutExpired:
                gateway.kill()
        flask.terminate()
        try:
            flask.wait(timeout=5)
        except subprocess.TimeoutExpired:
            flask.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("direct", "nginx", "both"), default="both")
    parser.add_argument("--nginx", type=Path, help="Путь к nginx.exe (нужен для режимов nginx и both).")
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=3, help="Число повторов каждого режима.")
    parser.add_argument("--csv", type=Path, default=Path("cpu_compare.csv"))
    args = parser.parse_args()
    modes = ("direct", "nginx") if args.mode == "both" else (args.mode,)
    if "nginx" in modes and not args.nginx:
        sys.exit("Для режима nginx укажите --nginx PATH_TO_NGINX_EXE")
    nginx_exe = args.nginx.resolve(strict=True) if args.nginx else None

    rows = []
    for repeat in range(1, args.repeats + 1):
        for mode in modes:
            run_dir = Path(tempfile.mkdtemp(prefix=f"cpu-{mode}-"))
            try:
                row = run_mode(mode, nginx_exe, args.requests, args.workers, run_dir)
            finally:
                shutil.rmtree(run_dir, ignore_errors=True)
            row["repeat"] = repeat
            rows.append(row)
            print(f"[{repeat}] {mode:6} 200={row['http200']:4} 429={row['http429']:4} "
                  f"до Flask={row['reached_flask']:4} время={row['wall_s']:.1f}с "
                  f"CPU Flask={row['flask_cpu_s']:.2f}с ({row['flask_cpu_pct']:.1f}%) "
                  f"CPU Nginx={row['nginx_cpu_s']:.2f}с ({row['nginx_cpu_pct']:.1f}%)", flush=True)
            time.sleep(2)

    fields = ["repeat", "mode", "requests", "workers", "http200", "http429", "other", "reached_flask",
              "wall_s", "rps", "flask_cpu_s", "nginx_cpu_s", "flask_cpu_pct", "nginx_cpu_pct",
              "flask_peak_pct", "nginx_peak_pct"]
    with args.csv.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fields, delimiter=";")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: (f"{row[k]:.3f}".replace(".", ",") if isinstance(row[k], float) else row[k])
                             for k in fields})
    print("\nСредние по повторам:")
    for mode in modes:
        group = [r for r in rows if r["mode"] == mode]
        avg = lambda key: statistics.mean(r[key] for r in group)
        print(f"  {mode:6} до Flask={avg('reached_flask'):.0f}  CPU Flask={avg('flask_cpu_s'):.2f}с "
              f"({avg('flask_cpu_pct'):.1f}%)  CPU Nginx={avg('nginx_cpu_s'):.2f}с ({avg('nginx_cpu_pct'):.1f}%)")
    print("Протокол:", args.csv)


if __name__ == "__main__":
    main()
