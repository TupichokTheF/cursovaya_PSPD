import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from threading import Thread
from contextlib import contextmanager, ExitStack
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEFAULT_NGINX = ROOT / "runtime/nginx-1.30.9/nginx.exe"


def has_pid(path, process):
    return path.is_file() and path.read_text(encoding="ascii").strip() == str(process.pid)


def wait_ready(process, pid_file, error_log):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        if has_pid(pid_file, process):
            try:
                with socket.create_connection(("127.0.0.1", 18080), timeout=0.25):
                    return
            except OSError:
                pass
        time.sleep(0.05)
    raise RuntimeError(f"Сервис не запустился. Подробности в {error_log}")


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def stop_nginx(process, cmd, run):
    try:
        if process.poll() is None and has_pid(run / "logs/nginx.pid", process):
            subprocess.run(cmd + ["-s", "quit"], cwd=run, check=True, timeout=5)
            process.wait(timeout=8)
    finally:
        stop_process(process)


@contextmanager
def local_nginx(executable):
    from flask_service import status_server

    executable = executable.resolve(strict=True)
    kit = Path.cwd() if Path("nginx.conf").is_file() else ROOT
    runs = kit / "results"
    runs.mkdir(exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="python-http-", dir=runs))
    logs = run / "logs"
    logs.mkdir()
    (run / "temp").mkdir()
    shutil.copyfile(kit / "nginx.conf", run / "nginx.conf")
    cmd = [str(executable), "-p", "./", "-c", "nginx.conf"]
    subprocess.run(cmd + ["-t"], cwd=run, check=True, timeout=10)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with ExitStack() as stack:
        backend = stack.enter_context(status_server(logs / "origin.jsonl"))
        thread = Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(backend.shutdown)
        gateway = subprocess.Popen(cmd, cwd=run, creationflags=flags)
        stack.callback(stop_nginx, gateway, cmd, run)
        wait_ready(gateway, logs / "nginx.pid", logs / "error.log")
        print("Каталог запуска:", run, flush=True)
        yield run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx", type=Path, default=DEFAULT_NGINX)
    args = parser.parse_args()
    try:
        with local_nginx(args.nginx):
            print("Стенд готов: http://127.0.0.1:18080/api/status (Ctrl+C для остановки)", flush=True)
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
