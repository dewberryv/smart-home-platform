"""Время. Вынесено в отдельный объект, чтобы в тестах можно было «перематывать» часы."""
from datetime import datetime, timedelta, timezone


class Clock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock(Clock):
    """Управляемые часы для тестов."""

    def __init__(self, start: datetime | None = None):
        self._now = start or datetime(2026, 11, 15, 14, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


def iso(dt: datetime) -> str:
    """datetime -> строка RFC 3339 в UTC, например 2026-11-15T14:32:07.123Z."""
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    """Строка RFC 3339 -> aware datetime (UTC, если пояс не указан)."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
