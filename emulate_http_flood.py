#!/usr/bin/env python3
import argparse
import csv
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional


SURGE_START_S = 60
SURGE_END_S = 180
TOTAL_S = 240
RATE_PER_MIN = 60
MIN_GAP_MS = 60_000 // RATE_PER_MIN
REGULAR_OFFSETS_S = (0, 4, 8)
FLOOD_SOURCES = tuple("flood-{}".format(i) for i in range(12))
LIVE_REQUESTS = 100
LIVE_INTERVAL_S = 0.5
LIMIT_PAUSE_S = 60 / RATE_PER_MIN
RECOVERY_WAIT_S = 12
ROUTE = "/api/status"
NGINX_LOG_FIELDS = (
    "remote_addr", "request_method", "http_user_agent",
    "request_time", "upstream_response_time", "bytes_sent",
)


def admitted(source, time_ms, next_allowed):
    """Модель для одного фиксированного правила, без очереди и допуска всплеска."""
    if time_ms < next_allowed.get(source, 0):
        return False
    next_allowed[source] = time_ms + MIN_GAP_MS
    return True


@dataclass
class Counts:
    normal_200: int = 0
    normal_429: int = 0
    flood_200: int = 0
    flood_429: int = 0

    @property
    def passed(self):
        return self.normal_200 + self.flood_200

    @property
    def blocked(self):
        return self.normal_429 + self.flood_429

    def add(self, other):
        self.normal_200 += other.normal_200
        self.normal_429 += other.normal_429
        self.flood_200 += other.flood_200
        self.flood_429 += other.flood_429


def simulate():
    next_allowed = {}  # Общая история всех фаз, отдельная квота у каждого источника.
    for second in range(TOTAL_S):
        counts = Counts()
        phase = "Фон" if second < SURGE_START_S else "После всплеска"
        # Три обычных клиента обращаются каждые 12 с, в разные моменты.
        for client, offset in enumerate(REGULAR_OFFSETS_S):
            if second % 12 == offset:
                if admitted("normal-{}".format(client), second * 1000, next_allowed):
                    counts.normal_200 += 1
                else:
                    counts.normal_429 += 1

        if SURGE_START_S <= second < SURGE_END_S:
            phase = "Всплеск"
            # Фиксированный синтетический профиль: пять событий за секунду
            # от каждого из двенадцати условных источников.
            for offset_ms in (0, 200, 400, 600, 800):
                time_ms = second * 1000 + offset_ms
                for source in FLOOD_SOURCES:
                    if admitted(source, time_ms, next_allowed):
                        counts.flood_200 += 1
                    else:
                        counts.flood_429 += 1
        yield second, phase, counts


def run_model(csv_path):
    timeline = list(simulate())
    if csv_path:
        with csv_path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file, delimiter=";")
            writer.writerow(("Секунда", "Фаза", "В приложение без лимита",
                             "В приложение с лимитом", "Отклонено с лимитом",
                             "Обычные 200", "Обычные 429", "Всплеск 200", "Всплеск 429"))
            for second, phase, c in timeline:
                writer.writerow((second, phase, c.passed + c.blocked, c.passed, c.blocked,
                                 c.normal_200, c.normal_429, c.flood_200, c.flood_429))
    totals = {}
    for _, phase, counts in timeline:
        totals.setdefault(phase, Counts()).add(counts)
    print(f"Модель limit_req: {RATE_PER_MIN}r/m на источник, без burst")
    print(f"{'Фаза':<18}{'Вход':>8}{'Допущено':>11}{'Отказано':>11}{'Отказано обычным':>19}")
    for phase, c in totals.items():
        print(f"{phase:<18}{c.passed + c.blocked:>8}{c.passed:>11}{c.blocked:>11}{c.normal_429:>19}")
    if csv_path:
        print("Посекундные результаты:", csv_path)


def get_local(path, label, timeout=4):
    command = [
        "curl.exe" if os.name == "nt" else "curl",
        "--disable", "--silent", "--show-error", "--noproxy", "*", "--http1.1",
        "--max-time", f"{max(timeout, 0.001):.3f}",
        "--header", f"X-Lab-Step: {label}", "--header", "Connection: close",
        "--dump-header", "-", "--no-buffer", "--output", os.devnull,
        f"http://127.0.0.1:18080{path}",
    ]
    started = time.monotonic()
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as curl:
        try:
            while True:
                status_line = curl.stdout.readline()
                if not status_line:
                    detail = curl.stderr.read().decode(errors="replace").strip()
                    raise OSError(detail or "curl завершился без HTTP-ответа")
                fields = status_line.split()
                if len(fields) < 2 or not fields[0].startswith(b"HTTP/") or not fields[1].isdigit():
                    raise OSError("Некорректная строка статуса в выводе curl")
                status = int(fields[1])
                retry_after = None
                for line in curl.stdout:
                    if line in (b"\r\n", b"\n"):
                        break
                    name, _, value = line.partition(b":")
                    if name.lower() == b"retry-after":
                        retry_after = value.decode("latin-1").strip()
                else:
                    raise OSError("curl завершился до получения всех заголовков ответа")
                if status >= 200 or status == 101:
                    elapsed = round((time.monotonic() - started) * 1000, 2)
                    return status, elapsed, retry_after
        finally:
            # Как и раньше, измеряем получение заголовков, не ждём полного тела.
            if curl.poll() is None:
                curl.kill()


@dataclass
class Observation:
    label: str
    phase: str
    timestamp: str
    status: Optional[int] = None
    duration: Optional[float] = None
    error: str = ""
    retry_after: Optional[str] = None
    gap: Optional[float] = None


def observe(label, phase, timeout):
    row = Observation(label, phase, datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
    try:
        row.status, row.duration, row.retry_after = get_local(ROUTE, label, timeout=timeout)
    except OSError as exc:
        row.error = str(exc)
    print(f"{label}  {phase}  GET {ROUTE}  HTTP {row.status or '—'}", flush=True)
    return row


def labelled_records(path, offset, label):
    records = []
    with path.open("rb") as file:
        file.seek(offset)
        for line in file:
            if not line.endswith(b"\n"):
                break
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"Некорректная запись в {path}")
            if row.get("step") == label:
                records.append(row)
    return records


def classify(status, edges, origins):
    if status is None or len(edges) != 1:
        return "Не подтверждено"
    edge = edges[0]
    if edge.get("uri") != ROUTE or edge.get("http") != status:
        return "Не подтверждено"
    if edge.get("limit") == "REJECTED":
        if status == 429 and edge.get("upstream") == "" and not origins:
            return "Блокировка Nginx"
    elif len(origins) == 1 and origins[0].get("uri") == "/status":
        if origins[0].get("http") == status and edge.get("upstream") == str(status):
            return "Ответ приложения"
    return "Не подтверждено"


def cooldown_seconds(header):
    value = (header or "").strip()
    if not value:
        return LIMIT_PAUSE_S
    if value.isascii() and value.isdigit():
        return max(LIMIT_PAUSE_S, float(value))
    try:
        until = parsedate_to_datetime(value)
        seconds = (until - datetime.now(timezone.utc)).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return LIMIT_PAUSE_S
    return max(LIMIT_PAUSE_S, seconds)


def record_evidence(row, files, offsets, writer, log_error):
    edges, origins = [], []
    decision = "Не подтверждено"
    deadline = time.monotonic() + 2
    while not log_error:
        try:
            edges = labelled_records(files[0], offsets[0], row.label)
            origins = labelled_records(files[1], offsets[1], row.label)
        except (OSError, ValueError) as exc:
            log_error = f"Ошибка сверки журналов: {exc}"
            break
        decision = classify(row.status, edges, origins)
        if row.status is None or decision != "Не подтверждено" or time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    error = row.error or log_error
    if decision == "Не подтверждено" and not error:
        error = "Записи прокси и сервиса не подтверждают результат"
    expected = "200" if row.phase == "Восстановление" else "200 или 429"
    # Переносим показатели только из однозначно найденной строки Nginx.
    edge = edges[0] if len(edges) == 1 else {}
    writer.writerow((row.timestamp, row.label, row.phase, ROUTE, expected, row.status,
                     row.duration, decision, error,
                     ",".join(str(item.get("limit", "")) for item in edges),
                     ",".join(str(item.get("upstream", "")) for item in edges),
                     len(edges) if not log_error else "", len(origins) if not log_error else "",
                     row.gap, row.retry_after, *(edge.get(key, "") for key in NGINX_LOG_FIELDS)))
    print(f"{row.label}  {decision}" + (f" — {error}" if error else ""), flush=True)
    return decision


def write_stats(path, rows):
    recovery = [r for r in rows if r["Условие"] == "Восстановление"]
    series = [r for r in rows if r["Условие"] != "Восстановление"]
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(("Этап", "Всего запросов", "HTTP 200", "HTTP 429", "Другие HTTP",
                         "Без HTTP-ответа", "Дошли до приложения", "Заблокировано Nginx",
                         "Решение не подтверждено", "Доля блокировок от всех запросов, %",
                         "Среднее время до заголовков, мс"))
        for phase, group in (("Основная серия", series), ("Восстановление", recovery), ("Итого", rows)):
            statuses = [r["Полученный HTTP"] for r in group]
            decisions = [r["Результат"] for r in group]
            durations = [float(r["Время до заголовков, мс"]) for r in group if r["Время до заголовков, мс"]]
            blocked = decisions.count("Блокировка Nginx")
            share = f"{100 * blocked / len(group):.2f}".replace(".", ",") if group else ""
            mean = f"{sum(durations) / len(durations):.2f}".replace(".", ",") if durations else ""
            writer.writerow((phase, len(group), statuses.count("200"), statuses.count("429"),
                             sum(s not in ("200", "429", "") for s in statuses), statuses.count(""),
                             decisions.count("Ответ приложения"), blocked, decisions.count("Не подтверждено"),
                             share, mean))


@contextmanager
def live_protocol(path):
    stats_path = path.with_name(path.stem + "_stats.csv")
    with path.open("w+", newline="", encoding="utf-8-sig") as file:
        yield file
        file.seek(0)
        write_stats(stats_path, list(csv.DictReader(file, delimiter=";")))
    print(f"Статистика: {stats_path}", flush=True)


def run_live(run_dir, csv_path, logs=None):
    prefix = uuid.uuid4().hex[:8]
    base = run_dir or Path.cwd()
    logs = logs or base / "logs"
    files = (logs / "edge.jsonl", logs / "origin.jsonl")
    path = csv_path or (base / ("live_" + prefix + ".csv"))
    if path.resolve() in (p.resolve() for p in files):
        raise ValueError("Для CSV выберите файл, отличный от журналов стенда.")
    offsets = ()
    log_error = ""
    try:
        offsets = tuple(p.stat().st_size for p in files)
    except OSError as exc:
        log_error = f"Журналы недоступны. Укажите --logs для текущего запуска. {exc}"
    print(f"Проверка http://127.0.0.1:18080{ROUTE}. Протокол: {path}")
    with live_protocol(path) as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(("UTC", "Метка X-Lab-Step", "Условие", "Путь", "Ожидаемый HTTP",
                         "Полученный HTTP", "Время до заголовков, мс", "Результат", "Ошибка",
                         "limit_req_status", "upstream_status", "Строк прокси", "Строк сервиса",
                         "От предыдущего старта, с", "Retry-After", *NGINX_LOG_FIELDS))
        previous_start = None
        recovery_at = None
        after_pause = False
        # Последний запрос из общего числа отведён под контроль REC.
        for attempt in range(1, LIVE_REQUESTS):
            started = time.monotonic()
            phase = f"Попытка {attempt}" + (" после паузы" if after_pause else "")
            row = observe(f"{prefix}-R{attempt}", phase, timeout=4)
            received_at = time.monotonic()
            if previous_start is not None:
                row.gap = round(started - previous_start, 3)
            previous_start = started
            decision = record_evidence(row, files, offsets, writer, log_error)
            f.flush()
            after_pause = decision == "Блокировка Nginx"
            if after_pause:
                pause = cooldown_seconds(row.retry_after)
                next_start = received_at + pause
                recovery_at = received_at + RECOVERY_WAIT_S
                print(f"Пауза после ограничения: минимум {pause:g} с.", flush=True)
            elif row.status == 200 and decision == "Ответ приложения":
                next_start = started + LIVE_INTERVAL_S
            else:
                print("Серия остановлена: ответ не подтверждает штатный обмен со стендом.", file=sys.stderr)
                return False
            if attempt == LIVE_REQUESTS - 1:
                next_start = max(next_start, recovery_at or received_at + RECOVERY_WAIT_S)
                print("Основная серия завершена. Ожидание контрольного запроса REC.", flush=True)
            time.sleep(max(0, next_start - time.monotonic()))
        started = time.monotonic()
        recovery = observe(f"{prefix}-REC", "Восстановление", timeout=4)
        recovery.gap = round(started - previous_start, 3)
        decision = record_evidence(recovery, files, offsets, writer, log_error)
        if recovery_at is None:
            print("Серия завершена без подтверждённой блокировки Nginx.", file=sys.stderr)
            return False
        recovered = recovery.status == 200 and decision == "Ответ приложения"
        print("Доступ восстановлен." if recovered else "Восстановление доступа не подтверждено.")
        return recovered


def main():
    parser = argparse.ArgumentParser(description="Проверка ограничения запросов из задания 4.2.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--model", action="store_true", help=f"Модель порога {RATE_PER_MIN} запросов в минуту без сетевых обращений.")
    mode.add_argument("--nginx", type=Path, help="Путь к nginx.exe, чтобы запустить стенд с nginx.conf из текущей папки.")
    mode.add_argument("--logs", type=Path, help="Каталог с edge.jsonl и origin.jsonl работающего стенда.")
    parser.add_argument("--csv", type=Path, help="Путь для записи результатов.")
    args = parser.parse_args()
    try:
        if args.model:
            run_model(args.csv)
            return 0
        if args.nginx:
            from start_lab import local_nginx
        with (local_nginx(args.nginx) if args.nginx else nullcontext(None)) as run:
            return 0 if run_live(run, args.csv, args.logs) else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Ошибка:", exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
