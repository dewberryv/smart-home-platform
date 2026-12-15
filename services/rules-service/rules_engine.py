"""Поиск дубликатов и конфликтов правил.

Логика перенесена из rules_engine.py десктопного прототипа (find_conflicts, rules_conflict,
conditions_can_overlap, rules_equal). Изменился только формат правила: теперь это объект из
контракта API: {deviceId, action, conditions{temperature, humidity, light, timeOfDay, motion}, timerMinutes}.
"""
from __future__ import annotations

from smarthome_common.conditions import parse_condition

NUMERIC_KEYS = ("temperature", "humidity", "light")
CATEGORY_KEYS = ("timeOfDay", "motion")
CONDITION_KEYS = NUMERIC_KEYS + CATEGORY_KEYS

CONDITION_LABELS = {
    "temperature": "температура",
    "humidity": "влажность",
    "light": "освещённость",
    "timeOfDay": "время суток",
    "motion": "движение",
}


def conditions_can_overlap(rule1: dict, rule2: dict) -> bool:
    """Могут ли оба правила сработать одновременно."""
    c1, c2 = rule1["conditions"], rule2["conditions"]
    for key in NUMERIC_KEYS:
        if c1.get(key) and c2.get(key):
            try:
                common = parse_condition(c1[key]).intersect(parse_condition(c2[key]))
            except ValueError:
                return False
            if common.is_empty():
                return False
    for key in CATEGORY_KEYS:
        if key in c1 and key in c2 and c1[key] != c2[key]:
            return False
    return True


def rules_conflict(rule1: dict, rule2: dict) -> bool:
    """Конфликт: то же устройство, разные действия и условия совместимы."""
    return (
        rule1["deviceId"] == rule2["deviceId"]
        and rule1["action"] != rule2["action"]
        and conditions_can_overlap(rule1, rule2)
    )


def rules_equal(rule1: dict, rule2: dict) -> bool:
    """Полное совпадение правил (устройство, действие, все условия и таймер)."""
    return (
        rule1["deviceId"] == rule2["deviceId"]
        and rule1["action"] == rule2["action"]
        and rule1["conditions"] == rule2["conditions"]
        and rule1.get("timerMinutes") == rule2.get("timerMinutes")
    )


def involved_conditions(rule1: dict, rule2: dict) -> list[str]:
    """Названия условий, которые задаёт хотя бы одно из правил."""
    c1, c2 = rule1["conditions"], rule2["conditions"]
    return [CONDITION_LABELS[key] for key in CONDITION_KEYS if key in c1 or key in c2]


def find_conflicts(rules: list[dict]) -> list[tuple[int, int, list[str]]]:
    """Все пары конфликтующих правил: (индекс1, индекс2, названия условий)."""
    conflicts = []
    for i in range(len(rules)):
        for j in range(i + 1, len(rules)):
            if rules_conflict(rules[i], rules[j]):
                conflicts.append((i, j, involved_conditions(rules[i], rules[j])))
    return conflicts
