"""Клиент для синхронных вызовов других сервисов: таймаут, повторы, circuit breaker."""
import logging
import threading
import time

import requests
from flask import g, has_request_context

from .clock import Clock

log = logging.getLogger("client")


class DependencyError(Exception):
    """Зависимый сервис не ответил: причина TIMEOUT или SERVICE_UNAVAILABLE."""

    def __init__(self, reason: str, attempts: int, detail: str = ""):
        super().__init__(f"{reason} после {attempts} попыток {detail}".strip())
        self.reason, self.attempts = reason, attempts


class CircuitBreaker:
    """«Предохранитель»: после N неудач подряд на время перестаёт вызывать сервис."""

    def __init__(self, failure_threshold: int = 5, reset_seconds: float = 10.0, clock: Clock | None = None):
        self.failure_threshold, self.reset_seconds = failure_threshold, reset_seconds
        self.clock, self._failures, self._opened_at = clock or Clock(), 0, None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._opened_at is not None and \
                (self.clock.now().timestamp() - self._opened_at) < self.reset_seconds

    def allow(self) -> bool:
        return not self.is_open  # после reset_seconds пропускаем «пробный» вызов (half-open)

    def success(self):
        with self._lock:
            self._failures, self._opened_at = 0, None

    def failure(self):
        with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._opened_at = self.clock.now().timestamp()


class ServiceClient:
    def __init__(self, base_url: str, *, timeout: float = 3.0, retries: int = 3, base_delay: float = 0.5,
                 breaker: CircuitBreaker | None = None, sleep=time.sleep):
        self.base_url, self.timeout, self.retries = base_url.rstrip("/"), timeout, retries
        self.base_delay, self.breaker, self._sleep = base_delay, breaker, sleep

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        """Выполняет запрос с повторами. Ответы 4xx возвращаются как есть (повторять бессмысленно).

        Повторы с нарастающей паузой (base, 2*base, 4*base) только при таймауте, обрыве связи и 5xx.
        """
        headers = dict(kwargs.pop("headers", {}) or {})
        if has_request_context():
            headers.setdefault("X-Request-Id", getattr(g, "trace_id", ""))
            headers.setdefault("X-Correlation-Id", getattr(g, "correlation_id", ""))
        if self.breaker and not self.breaker.allow():
            raise DependencyError("SERVICE_UNAVAILABLE", 0, "(circuit breaker открыт)")

        reason, attempts = "SERVICE_UNAVAILABLE", 0
        for attempt in range(self.retries + 1):
            attempts += 1
            try:
                resp = requests.request(method, self.base_url + path, headers=headers, timeout=self.timeout,
                                        **kwargs)
                if resp.status_code < 500:
                    if self.breaker:
                        self.breaker.success()
                    return resp
                reason = "SERVICE_UNAVAILABLE"
            except requests.Timeout:
                reason = "TIMEOUT"
            except requests.RequestException:
                reason = "SERVICE_UNAVAILABLE"
            if attempt < self.retries:
                delay = self.base_delay * (2 ** attempt)
                log.warning("%s %s: %s, попытка %d/%d, повтор через %.2f с", method, path, reason,
                            attempts, self.retries + 1, delay)
                self._sleep(delay)
        if self.breaker:
            self.breaker.failure()
        raise DependencyError(reason, attempts)
