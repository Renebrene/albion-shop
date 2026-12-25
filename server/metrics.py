"""Лёгкие Prometheus-метрики процесса (этап 5.4, без внешних зависимостей).

Метрики принадлежат экземпляру приложения (`Metrics()` в `create_app`),
поэтому несколько приложений в тестах не смешивают счётчики. Формат
экспозиции — Prometheus text 0.0.4; `/metrics` отдаёт также gauges о
хранилище, очереди задач, памяти, диске и GPU, которые собирает `main.py`.

Кардинальность ограничена: в метках HTTP-запросов только метод, шаблон
маршрута (`/api/v1/s/{sid}/compose`) и код ответа — без `sid` и сырых URL.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field

# Бакеты гистограммы латентности, секунды.
BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)


def escape_label(value: str) -> str:
    """Экранирование значения метки по правилам Prometheus."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{key}="{escape_label(str(val))}"' for key, val in labels.items())
    return "{" + inner + "}"


def _fmt(value: float) -> str:
    if value == float("inf"):
        return "+Inf"
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


@dataclass
class _Histogram:
    buckets: list[int] = field(default_factory=lambda: [0] * (len(BUCKETS) + 1))
    count: int = 0
    total: float = 0.0

    def observe(self, seconds: float) -> None:
        value = max(0.0, float(seconds))
        for idx, bound in enumerate(BUCKETS):
            if value <= bound:
                self.buckets[idx] += 1
        self.buckets[-1] += 1
        self.count += 1
        self.total += value


class Metrics:
    """Потокобезопасный реестр HTTP-метрик и in-flight запросов."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self._requests: dict[tuple[str, str, str], int] = {}
        self._errors: dict[str, int] = {}
        self._durations: dict[tuple[str, str], _Histogram] = {}
        self._in_flight = 0

    # ------------------------------------------------------------------ #
    # Наблюдение
    # ------------------------------------------------------------------ #
    def request_started(self) -> None:
        with self._lock:
            self._in_flight += 1

    def request_finished(self, method: str, route: str, status: int, seconds: float) -> None:
        method = method.upper()
        code = str(int(status))
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            key = (method, route, code)
            self._requests[key] = self._requests.get(key, 0) + 1
            if int(status) >= 400:
                self._errors[code] = self._errors.get(code, 0) + 1
            self._durations.setdefault((method, route), _Histogram()).observe(seconds)

    def snapshot(self) -> dict[str, object]:
        """Снимок счётчиков (для тестов и отладки)."""
        with self._lock:
            return {
                "requests": dict(self._requests),
                "errors": dict(self._errors),
                "in_flight": self._in_flight,
                "histograms": {
                    key: {"count": h.count, "sum": h.total, "buckets": list(h.buckets)}
                    for key, h in self._durations.items()
                },
            }

    # ------------------------------------------------------------------ #
    # Экспозиция
    # ------------------------------------------------------------------ #
    def render(self, gauges: list[str] | None = None) -> str:
        lines: list[str] = []

        def metric(name: str, kind: str, help_text: str) -> None:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")

        with self._lock:
            requests = sorted(self._requests.items())
            errors = sorted(self._errors.items())
            durations = sorted(self._durations.items())
            in_flight = self._in_flight

        metric(
            "studio_http_requests_total",
            "counter",
            "Всего HTTP-запросов по методу/маршруту/статусу.",
        )
        for (method, route, status), value in requests:
            labels = _labels({"method": method, "route": route, "status": status})
            lines.append(f"studio_http_requests_total{labels} {value}")

        metric("studio_http_errors_total", "counter", "HTTP-ответы 4xx/5xx по коду статуса.")
        for status, value in errors:
            lines.append(f"studio_http_errors_total{_labels({'status': status})} {value}")

        metric(
            "studio_http_request_duration_seconds",
            "histogram",
            "Длительность HTTP-запросов, секунды (метки method/route).",
        )
        for (method, route), hist in durations:
            base = {"method": method, "route": route}
            for idx, bound in enumerate(BUCKETS):
                labels = _labels({**base, "le": _fmt(bound)})
                lines.append(
                    f"studio_http_request_duration_seconds_bucket{labels} {hist.buckets[idx]}"
                )
            inf_labels = _labels({**base, "le": "+Inf"})
            lines.append(
                f"studio_http_request_duration_seconds_bucket{inf_labels} {hist.buckets[-1]}"
            )
            lines.append(
                f"studio_http_request_duration_seconds_sum{_labels(base)} {repr(hist.total)}"
            )
            lines.append(f"studio_http_request_duration_seconds_count{_labels(base)} {hist.count}")

        metric("studio_http_requests_in_flight", "gauge", "Запросы, выполняющиеся сейчас.")
        lines.append(f"studio_http_requests_in_flight {in_flight}")

        metric("studio_uptime_seconds", "gauge", "Время с момента создания приложения, секунды.")
        lines.append(f"studio_uptime_seconds {repr(max(0.0, time.time() - self.started_at))}")

        if gauges:
            lines.extend(gauges)
        return "\n".join(lines) + "\n"


def gauge(
    name: str,
    help_text: str,
    value: float | int,
    labels: dict[str, str] | None = None,
) -> str:
    """HELP/TYPE + одна строка gauge (для сборки блока gauges в main.py)."""
    return (
        f"# HELP {name} {help_text}\n"
        f"# TYPE {name} gauge\n"
        f"{name}{_labels(labels or {})} {_fmt(float(value))}"
    )


def gauge_family(
    name: str,
    help_text: str,
    samples: list[tuple[dict[str, str], float | int]],
) -> list[str]:
    """Семейство gauge с метками; пустой список — метрика не экспортируется."""
    if not samples:
        return []
    out = [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
    for labels, value in samples:
        out.append(f"{name}{_labels(labels)} {_fmt(float(value))}")
    return out


def process_rss_bytes() -> int:
    """Текущий RSS процесса: /proc/self/statm, fallback — resource.getrusage."""
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            statm = fh.read().split()
        pages = int(statm[1])
        return pages * int(os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
    except Exception:
        return 0
