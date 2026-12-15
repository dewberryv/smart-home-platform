"""Язык условий правил: «>25», "<=40.5», «=1».

Перенесено из rules_engine.py десктопного прототипа без изменения логики.
Используется и rules-service (поиск конфликтов), и automation-service (проверка срабатывания),
поэтому лежит в общей библиотеке: это общий «язык» двух сервисов.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

_CONDITION_RE = re.compile(r"^\s*(>=|<=|>|<|=)\s*(-?\d+(?:\.\d+)?)\s*$")


@dataclass(frozen=True)
class Interval:
    """Числовой промежуток с признаком включения границ."""

    low: float = -math.inf
    low_closed: bool = False
    high: float = math.inf
    high_closed: bool = False

    def intersect(self, other: "Interval") -> "Interval":
        if self.low > other.low:
            low, low_closed = self.low, self.low_closed
        elif self.low < other.low:
            low, low_closed = other.low, other.low_closed
        else:
            low, low_closed = self.low, self.low_closed and other.low_closed

        if self.high < other.high:
            high, high_closed = self.high, self.high_closed
        elif self.high > other.high:
            high, high_closed = other.high, other.high_closed
        else:
            high, high_closed = self.high, self.high_closed and other.high_closed

        return Interval(low, low_closed, high, high_closed)

    def is_empty(self) -> bool:
        if self.low > self.high:
            return True
        if self.low == self.high:
            return not (self.low_closed and self.high_closed)
        return False

    def contains(self, value: float) -> bool:
        if value < self.low or value > self.high:
            return False
        if value == self.low and not self.low_closed:
            return False
        if value == self.high and not self.high_closed:
            return False
        return True


def parse_condition(text: str) -> Interval:
    """'>25' -> Interval(25, открыт, +inf). Некорректная строка -> ValueError."""
    match = _CONDITION_RE.match(str(text))
    if not match:
        raise ValueError(f"Некорректное условие: {text!r}")
    operator, raw_value = match.groups()
    value = float(raw_value)
    if operator == ">":
        return Interval(low=value, low_closed=False)
    if operator == ">=":
        return Interval(low=value, low_closed=True)
    if operator == "<":
        return Interval(high=value, high_closed=False)
    if operator == "<=":
        return Interval(high=value, high_closed=True)
    return Interval(low=value, low_closed=True, high=value, high_closed=True)


def condition_matches(text: str, value) -> bool:
    """Выполняется ли условие при текущем показании.

    Битое условие или отсутствие показания считаются невыполненным: лучше не включить
    прибор, чем включить его по ошибке в данных (то же правило, что в прототипе).
    """
    if value is None:
        return False
    try:
        return parse_condition(text).contains(float(value))
    except (ValueError, TypeError):
        return False


def time_of_day(hour: int) -> str:
    """Время суток по часу (границы как в get_time_of_day прототипа)."""
    if 6 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "day"
    if 18 <= hour < 23:
        return "evening"
    return "night"
