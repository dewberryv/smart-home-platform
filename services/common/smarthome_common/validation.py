"""Минимальная валидация входных данных. Собирает все ошибки сразу и отдаёт 422."""
import uuid as _uuid
from datetime import datetime

from flask import request

from .clock import parse_iso
from .problem import ApiError, bad_request, not_found


def json_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise bad_request("Тело запроса должно быть JSON-объектом")
    return data


def parse_uuid(value, *, as_404=True) -> str:
    """Проверяет UUID из пути. Некорректный идентификатор = такого объекта нет (404)."""
    try:
        return str(_uuid.UUID(str(value)))
    except ValueError:
        if as_404:
            raise not_found()
        raise bad_request("Некорректный идентификатор")


def idempotency_key() -> str:
    key = request.headers.get("Idempotency-Key")
    if not key:
        raise bad_request("Отсутствует обязательный заголовок Idempotency-Key")
    try:
        return str(_uuid.UUID(key))
    except ValueError:
        raise bad_request("Idempotency-Key должен быть UUID")


def page_args() -> tuple[int, int]:
    def to_int(name, default, lo, hi):
        raw = request.args.get(name, default)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise bad_request(f"Параметр {name} должен быть целым числом")
        if not lo <= value <= hi:
            raise bad_request(f"Параметр {name} должен быть в диапазоне {lo}..{hi}")
        return value

    return to_int("page", 1, 1, 10**9), to_int("size", 20, 1, 100)


def page_body(items: list, page: int, size: int, total: int) -> dict:
    return {"items": items, "page": page, "size": size, "totalItems": total}


def datetime_arg(name: str):
    raw = request.args.get(name)
    if raw is None:
        return None
    try:
        return parse_iso(raw)
    except ValueError:
        raise bad_request(f"Параметр {name} должен быть датой-временем в формате RFC 3339")


class Fields:
    """Проверка полей JSON-тела. Методы возвращают значение или None и копят ошибки."""

    def __init__(self, body: dict):
        self.body, self.errors = body, []

    def _err(self, field, message):
        self.errors.append({"field": field, "message": message})

    def _get(self, field, required):
        value = self.body.get(field)
        if value is None:
            if required:
                self._err(field, "Поле обязательно")
            return None
        return value

    def string(self, field, *, min_len=1, max_len=100, required=True):
        v = self._get(field, required)
        if v is None:
            return None
        if not isinstance(v, str) or not (min_len <= len(v.strip()) and len(v) <= max_len):
            self._err(field, f"Строка длиной {min_len}..{max_len} символов")
            return None
        return v.strip()

    def enum(self, field, allowed, *, required=True, default=None):
        v = self._get(field, required and default is None)
        if v is None:
            return default
        if v not in allowed:
            self._err(field, f"Допустимые значения: {', '.join(allowed)}")
            return None
        return v

    def number(self, field, lo, hi, *, integer=False, required=False):
        v = self._get(field, required)
        if v is None:
            return None
        ok_type = isinstance(v, int) if integer else isinstance(v, (int, float))
        if isinstance(v, bool) or not ok_type or not lo <= v <= hi:
            kind = "целое число" if integer else "число"
            self._err(field, f"Ожидается {kind} в диапазоне {lo}..{hi}")
            return None
        return v

    def boolean(self, field, *, required=False):
        v = self._get(field, required)
        if v is None:
            return None
        if not isinstance(v, bool):
            self._err(field, "Ожидается true или false")
            return None
        return v

    def uuid(self, field, *, required=True):
        v = self._get(field, required)
        if v is None:
            return None
        try:
            return str(_uuid.UUID(str(v)))
        except ValueError:
            self._err(field, "Ожидается UUID")
            return None

    def datetime(self, field, *, required=False) -> datetime | None:
        v = self._get(field, required)
        if v is None:
            return None
        try:
            return parse_iso(str(v))
        except ValueError:
            self._err(field, "Ожидается дата-время в формате RFC 3339")
            return None

    def check(self):
        if self.errors:
            fields = ", ".join(e["field"] for e in self.errors)
            raise ApiError(422, "validation-error", "Ошибка валидации", f"Некорректные поля: {fields}",
                           errors=self.errors)
