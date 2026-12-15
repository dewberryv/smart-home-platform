"""Ядро automation-service: проверка правил, команды устройствам, таймеры, компенсации.

Главная идея надёжности («сага» из лабораторной №3):
  1. решение о команде фиксируется в БД до обращения к home-service (ActiveAction = PENDING + Timer);
  2. команда уходит с постоянным Idempotency-Key (commandId), поэтому повтор безопасен;
  3. при неудаче выполняется КОМПЕНСАЦИЯ: таймер отменяется, действие получает FAILED, публикуется
     automation.command-failed;
  4. если сервис упал после шага 1, фоновая задача восстановления находит PENDING и повторяет команду.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from zoneinfo import ZoneInfo

from smarthome_common.clients import DependencyError
from smarthome_common.clock import iso, parse_iso
from smarthome_common.conditions import condition_matches, time_of_day
from smarthome_common.events import make_event

log = logging.getLogger("automation")

NUMERIC_KEYS = ("temperature", "humidity", "light")
METRICS = NUMERIC_KEYS + ("motion",)
OPPOSITE = {"turn_on": "turn_off", "turn_off": "turn_on"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS rules_copy (rule_id TEXT PRIMARY KEY, home_id TEXT NOT NULL, device_id TEXT NOT NULL,
    action TEXT NOT NULL, conditions TEXT NOT NULL, timer_minutes INTEGER);
CREATE TABLE IF NOT EXISTS home_state (home_id TEXT PRIMARY KEY, rules_loaded INTEGER NOT NULL DEFAULT 0,
    snapshot_loaded INTEGER NOT NULL DEFAULT 0, temperature REAL, humidity REAL, light INTEGER, motion INTEGER,
    snapshot_at TEXT, received_at TEXT);
CREATE TABLE IF NOT EXISTS active_actions (device_id TEXT PRIMARY KEY, home_id TEXT NOT NULL, action TEXT NOT NULL,
    rule_id TEXT NOT NULL, status TEXT NOT NULL, command_id TEXT NOT NULL, correlation_id TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS timers (id TEXT PRIMARY KEY, home_id TEXT NOT NULL, device_id TEXT NOT NULL UNIQUE,
    rule_id TEXT NOT NULL, action TEXT NOT NULL, duration_minutes INTEGER NOT NULL, started_at TEXT NOT NULL,
    ends_at TEXT NOT NULL, status TEXT NOT NULL, reverse_command_id TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    first_failed_at TEXT, alerted INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, last_event_at TEXT);
"""


def rule_matches(rule: dict, sensors: dict, tod: str) -> bool:
    """Все ли условия правила выполнены (rule_matches прототипа)."""
    c = rule["conditions"]
    for key in NUMERIC_KEYS:
        if c.get(key) and not condition_matches(c[key], sensors.get(key)):
            return False
    if c.get("timeOfDay") and c["timeOfDay"] != tod:
        return False
    if "motion" in c and (sensors.get("motion") is None or c["motion"] != bool(sensors["motion"])):
        return False
    return True


class AutomationEngine:
    def __init__(self, *, db, clock, outbox, access, home, rules, telemetry, cfg):
        self.db, self.clock, self.outbox, self.access = db, clock, outbox, access
        self.home, self.rules, self.telemetry, self.cfg = home, rules, telemetry, cfg
        db.executescript(SCHEMA)
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=cfg.get("workers", 4), thread_name_prefix="command")
        self._cv, self._inflight = threading.Condition(), 0

    # ------------------------------------------------------------------ служебное
    def _lock(self, key: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())

    def _submit(self, fn, *args):
        with self._cv:
            self._inflight += 1

        def run():
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                log.exception("ошибка фоновой задачи")
            finally:
                with self._cv:
                    self._inflight -= 1
                    self._cv.notify_all()

        self._pool.submit(run)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Ждёт завершения отправленных команд (нужно тестам и демонстрации)."""
        with self._cv:
            return self._cv.wait_for(lambda: self._inflight == 0, timeout)

    def _emit(self, routing_key: str, payload: dict, correlation_id: str | None = None):
        self.outbox.add(routing_key, make_event(routing_key, payload, clock=self.clock, correlation_id=correlation_id))

    # ------------------------------------------------------------------ события
    def on_event(self, routing_key: str, envelope: dict):
        p = envelope["payload"]
        if routing_key == "home.home-created":
            self.access.add(p["homeId"], p["ownerId"], p["timezone"])
            self.db.execute("INSERT OR IGNORE INTO home_state (home_id) VALUES (?)", (p["homeId"],))
        elif routing_key == "home.home-deleted":
            with self.db.transaction():
                for table in ("rules_copy", "home_state", "active_actions", "timers"):
                    self.db.execute(f"DELETE FROM {table} WHERE home_id=?", (p["homeId"],))
                self.access.remove(p["homeId"])
        elif routing_key == "rules.rule-created":
            self._store_rule(p["rule"])
        elif routing_key == "rules.rule-deleted":
            self.db.execute("DELETE FROM rules_copy WHERE rule_id=?", (p["ruleId"],))
        elif routing_key.startswith("telemetry.reading-recorded."):
            self.on_reading(envelope)

    def _store_rule(self, rule: dict):
        self.db.execute("INSERT OR REPLACE INTO rules_copy VALUES (?,?,?,?,?,?)",
                        (rule["id"], rule["homeId"], rule["deviceId"], rule["action"],
                         json.dumps(rule["conditions"], ensure_ascii=False), rule.get("timerMinutes")))

    def on_reading(self, envelope: dict):
        """Новое показание: обновить снимок и проверить правила дома."""
        p, home_id = envelope["payload"], envelope["payload"]["homeId"]
        if not self.access.get(home_id):
            log.warning("показание для неизвестного дома %s пропущено", home_id)
            return
        with self._lock(home_id):  # показания одного дома обрабатываются строго по одному
            with self.db.transaction():
                self.db.execute("INSERT OR IGNORE INTO home_state (home_id) VALUES (?)", (home_id,))
                st = self.db.one("SELECT * FROM home_state WHERE home_id=?", (home_id,))
                occurred = iso(parse_iso(envelope["occurredAt"]))
                if st["snapshot_at"] and occurred < st["snapshot_at"]:
                    log.info("устаревшее показание %s отброшено (старше снимка)", p.get("readingId"))
                    return
                for m in METRICS:
                    if m in p:
                        self.db.execute(f"UPDATE home_state SET {m}=? WHERE home_id=?",
                                        (int(p[m]) if m == "motion" else p[m], home_id))
                self.db.execute("UPDATE home_state SET snapshot_at=?, received_at=? WHERE home_id=?",
                                (occurred, iso(self.clock.now()), home_id))
            self.evaluate_home(home_id)

    # ------------------------------------------------------------------ холодный старт (синхронные вызовы)
    def ensure_loaded(self, home_id: str):
        st = self.db.one("SELECT * FROM home_state WHERE home_id=?", (home_id,))
        if not st["rules_loaded"]:
            try:
                page = 1
                while True:
                    r = self.rules.request("GET", f"/internal/v1/homes/{home_id}/rules",
                                           params={"page": page, "size": 100})
                    if r.status_code != 200:
                        raise DependencyError("SERVICE_UNAVAILABLE", 1, f"rules-service {r.status_code}")
                    body = r.json()
                    for rule in body["items"]:
                        self._store_rule(rule)
                    if page * body["size"] >= body["totalItems"]:
                        break
                    page += 1
                self.db.execute("UPDATE home_state SET rules_loaded=1 WHERE home_id=?", (home_id,))
            except DependencyError as exc:
                log.warning("не удалось загрузить правила дома %s: %s", home_id, exc)
        if not st["snapshot_loaded"]:
            try:
                r = self.telemetry.request("GET", f"/internal/v1/homes/{home_id}/readings/latest")
                if r.status_code == 200:  # достраиваем только отсутствующие метрики
                    latest = r.json()
                    for m in METRICS:
                        if m in latest and st[m] is None:
                            self.db.execute(f"UPDATE home_state SET {m}=? WHERE home_id=?",
                                            (int(latest[m]) if m == "motion" else latest[m], home_id))
                if r.status_code in (200, 404):
                    self.db.execute("UPDATE home_state SET snapshot_loaded=1 WHERE home_id=?", (home_id,))
            except DependencyError as exc:
                log.warning("не удалось получить снимок дома %s: %s", home_id, exc)

    # ------------------------------------------------------------------ проверка правил
    def evaluate_home(self, home_id: str, *, periodic: bool = False):
        """Проверка правил дома. periodic=True: плановая проверка раз в минуту (не по новому показанию)."""
        with self._lock(home_id):
            self.ensure_loaded(home_id)
            st = self.db.one("SELECT * FROM home_state WHERE home_id=?", (home_id,))
            home = self.access.get(home_id)
            if not st or not home:
                return
            now = self.clock.now()
            if periodic:
                # Без свежих показаний решать нечего: иначе условие «температура > 25» по устаревшему снимку
                # продлевало бы таймер бесконечно, даже если датчики давно молчат.
                if not st["received_at"] or \
                        (now - parse_iso(st["received_at"])).total_seconds() > self.cfg["snapshot_max_age"]:
                    return
            tod = time_of_day(now.astimezone(ZoneInfo(home["timezone"])).hour)
            sensors = {m: (None if st[m] is None else (bool(st[m]) if m == "motion" else st[m])) for m in METRICS}
            for row in self.db.query("SELECT * FROM rules_copy WHERE home_id=? ORDER BY rowid", (home_id,)):
                rule = {**row, "conditions": json.loads(row["conditions"])}
                if rule_matches(rule, sensors, tod):
                    self.fire(home_id, rule, now)

    def evaluate_all(self):
        """Раз в минуту: время суток могло смениться, а показаний при этом не было."""
        for row in self.db.query("SELECT home_id FROM home_state"):
            self.evaluate_home(row["home_id"], periodic=True)

    def fire(self, home_id: str, rule: dict, now):
        device, action, minutes = rule["device_id"], rule["action"], rule["timer_minutes"]
        active = self.db.one("SELECT * FROM active_actions WHERE device_id=?", (device,))
        if active and active["action"] == action and active["status"] in ("APPLIED", "PENDING"):
            if minutes and active["status"] == "APPLIED":  # устройство уже в нужном состоянии: продлеваем таймер
                self._extend_or_start_timer(home_id, rule, now)
            return
        from flask import g, has_app_context
        correlation = getattr(g, "correlation_id", None) if has_app_context() else None
        command_id = str(uuid.uuid4())
        with self.db.transaction():  # шаг 1: решение фиксируется ДО вызова home-service
            self.db.execute("INSERT OR REPLACE INTO active_actions VALUES (?,?,?,?,?,?,?,?)",
                            (device, home_id, action, rule["rule_id"], "PENDING", command_id,
                             correlation or str(uuid.uuid4()), iso(now)))
            self.db.execute("DELETE FROM timers WHERE device_id=?", (device,))  # новое решение отменяет старый таймер
            if minutes:
                self._insert_timer(home_id, rule, now)
        self._submit(self.apply_command, device)

    def _insert_timer(self, home_id: str, rule: dict, now):
        self.db.execute(
            "INSERT INTO timers (id, home_id, device_id, rule_id, action, duration_minutes, started_at, ends_at, status)"
            " VALUES (?,?,?,?,?,?,?,?,'ACTIVE')",
            (str(uuid.uuid4()), home_id, rule["device_id"], rule["rule_id"], rule["action"], rule["timer_minutes"],
             iso(now), iso(now + timedelta(minutes=rule["timer_minutes"]))))

    def _timer_payload(self, t: dict) -> dict:
        return {"timerId": t["id"], "homeId": t["home_id"], "ruleId": t["rule_id"], "deviceId": t["device_id"],
                "action": t["action"], "durationMinutes": t["duration_minutes"], "endsAt": t["ends_at"]}

    def _extend_or_start_timer(self, home_id: str, rule: dict, now):
        with self.db.transaction():
            t = self.db.one("SELECT * FROM timers WHERE device_id=?", (rule["device_id"],))
            if t is None:
                self._insert_timer(home_id, rule, now)
                t = self.db.one("SELECT * FROM timers WHERE device_id=?", (rule["device_id"],))
                self.db.execute("UPDATE timers SET last_event_at=? WHERE id=?", (iso(now), t["id"]))
                self._emit("automation.timer-started", self._timer_payload(t))
            elif t["status"] == "ACTIVE":
                ends = iso(now + timedelta(minutes=rule["timer_minutes"]))
                self.db.execute("UPDATE timers SET ends_at=?, duration_minutes=? WHERE id=?",
                                (ends, rule["timer_minutes"], t["id"]))
                last = parse_iso(t["last_event_at"]) if t["last_event_at"] else None
                # событие «таймер продлён» не чаще заданного интервала, иначе журнал забьётся
                if last is None or (now - last).total_seconds() >= self.cfg["extend_event_interval"]:
                    t = self.db.one("SELECT * FROM timers WHERE id=?", (t["id"],))
                    self.db.execute("UPDATE timers SET last_event_at=? WHERE id=?", (iso(now), t["id"]))
                    self._emit("automation.timer-extended", self._timer_payload(t))

    # ------------------------------------------------------------------ отправка команды и компенсация
    def apply_command(self, device_id: str):
        with self._lock("device:" + device_id):  # команды одному устройству идут строго по очереди
            row = self.db.one("SELECT * FROM active_actions WHERE device_id=?", (device_id,))
            if not row or row["status"] != "PENDING":
                return
            command_id, action = row["command_id"], row["action"]
            try:
                r = self.home.request("POST", f"/internal/v1/devices/{device_id}/commands", json={"action": action},
                                      headers={"Idempotency-Key": command_id,
                                               "X-Correlation-Id": row["correlation_id"] or ""})
            except DependencyError as exc:
                return self.compensate(row, exc.reason, exc.attempts)
            if r.status_code == 200:
                return self._command_applied(row)
            if r.status_code == 404:
                return self.compensate(row, "DEVICE_NOT_FOUND", 1)
            return self.compensate(row, "SERVICE_UNAVAILABLE", 1)

    def _command_applied(self, row: dict):
        with self.db.transaction():
            cur = self.db.one("SELECT * FROM active_actions WHERE device_id=?", (row["device_id"],))
            if not cur or cur["command_id"] != row["command_id"]:
                return  # за это время принято более новое решение
            self.db.execute("UPDATE active_actions SET status='APPLIED', updated_at=? WHERE device_id=?",
                            (iso(self.clock.now()), row["device_id"]))
            corr = row["correlation_id"]
            self._emit("automation.rule-fired", {"homeId": row["home_id"], "ruleId": row["rule_id"],
                                                 "deviceId": row["device_id"], "action": row["action"],
                                                 "commandId": row["command_id"]}, corr)
            t = self.db.one("SELECT * FROM timers WHERE device_id=?", (row["device_id"],))
            if t and t["status"] == "ACTIVE":
                self.db.execute("UPDATE timers SET last_event_at=? WHERE id=?", (iso(self.clock.now()), t["id"]))
                self._emit("automation.timer-started", self._timer_payload(t), corr)

    def compensate(self, row: dict, reason: str, attempts: int):
        """Компенсация: отменить таймер, пометить действие FAILED, сообщить об ошибке."""
        with self.db.transaction():
            cur = self.db.one("SELECT * FROM active_actions WHERE device_id=?", (row["device_id"],))
            if not cur or cur["command_id"] != row["command_id"]:
                return
            t = self.db.one("SELECT * FROM timers WHERE device_id=?", (row["device_id"],))
            self.db.execute("DELETE FROM timers WHERE device_id=?", (row["device_id"],))
            self.db.execute("UPDATE active_actions SET status='FAILED', updated_at=? WHERE device_id=?",
                            (iso(self.clock.now()), row["device_id"]))
            payload = {"homeId": row["home_id"], "deviceId": row["device_id"], "action": row["action"],
                       "commandId": row["command_id"], "reason": reason, "attempts": attempts}
            if t:
                payload["cancelledTimerId"] = t["id"]
            self._emit("automation.command-failed", payload, row["correlation_id"])
        log.error("команда %s устройству %s не выполнена (%s, попыток: %s): выполнена компенсация",
                  row["action"], row["device_id"], reason, attempts)

    # ------------------------------------------------------------------ таймеры и восстановление
    def tick(self):
        """Вызывается планировщиком (по умолчанию раз в 5 с): истёкшие таймеры и «зависшие» PENDING."""
        now = self.clock.now()
        due = self.db.query("SELECT id FROM timers WHERE ends_at<=? AND (next_attempt_at IS NULL OR next_attempt_at<=?)"
                            " ORDER BY ends_at", (iso(now), iso(now)))
        for row in due:
            self.expire_timer(row["id"])
        limit = iso(now - timedelta(seconds=self.cfg["pending_recovery_seconds"]))
        for row in self.db.query("SELECT device_id FROM active_actions WHERE status='PENDING' AND updated_at<=?", (limit,)):
            log.warning("восстановление: повторяю команду для %s", row["device_id"])
            self._submit(self.apply_command, row["device_id"])

    def expire_timer(self, timer_id: str):
        t = self.db.one("SELECT * FROM timers WHERE id=?", (timer_id,))
        if not t:
            return
        with self._lock("device:" + t["device_id"]):
            reverse = OPPOSITE[t["action"]]
            if not t["reverse_command_id"]:  # ключ обратной команды запоминается: повторы идемпотентны
                t["reverse_command_id"] = str(uuid.uuid4())
                self.db.execute("UPDATE timers SET reverse_command_id=?, status='EXPIRED_PENDING' WHERE id=?",
                                (t["reverse_command_id"], t["id"]))
            now = self.clock.now()
            try:
                r = self.home.request("POST", f"/internal/v1/devices/{t['device_id']}/commands",
                                      json={"action": reverse}, headers={"Idempotency-Key": t["reverse_command_id"]})
                failure = None if r.status_code in (200, 404) else ("SERVICE_UNAVAILABLE", 1)
                missing = r.status_code == 404
            except DependencyError as exc:
                failure, missing = (exc.reason, exc.attempts), False
            if failure is None:
                with self.db.transaction():
                    self.db.execute("DELETE FROM timers WHERE id=?", (t["id"],))
                    if missing:
                        self.db.execute("DELETE FROM active_actions WHERE device_id=?", (t["device_id"],))
                        self._emit("automation.command-failed", {
                            "homeId": t["home_id"], "deviceId": t["device_id"], "action": reverse,
                            "commandId": t["reverse_command_id"], "reason": "DEVICE_NOT_FOUND", "attempts": 1,
                            "cancelledTimerId": t["id"]})
                    else:
                        self.db.execute("INSERT OR REPLACE INTO active_actions VALUES (?,?,?,?,?,?,?,?)",
                                        (t["device_id"], t["home_id"], reverse, t["rule_id"], "APPLIED",
                                         t["reverse_command_id"], str(uuid.uuid4()), iso(now)))
                        self._emit("automation.timer-expired", {"timerId": t["id"], "homeId": t["home_id"],
                                                                "deviceId": t["device_id"], "reverseAction": reverse})
                return
            # обратная команда не прошла: таймер остаётся, повторим на следующих тиках с нарастающей паузой
            attempts = t["attempts"] + 1
            first = t["first_failed_at"] or iso(now)
            pause = min(300, self.cfg["tick_interval"] * (2 ** min(attempts, 6)))
            alert = (not t["alerted"]) and (now - parse_iso(first)).total_seconds() >= self.cfg["expiry_alert_seconds"]
            with self.db.transaction():
                self.db.execute("UPDATE timers SET attempts=?, first_failed_at=?, next_attempt_at=?, alerted=? WHERE id=?",
                                (attempts, first, iso(now + timedelta(seconds=pause)), int(alert or t["alerted"]), t["id"]))
                if alert:
                    self._emit("automation.command-failed", {
                        "homeId": t["home_id"], "deviceId": t["device_id"], "action": reverse,
                        "commandId": t["reverse_command_id"], "reason": failure[0], "attempts": attempts})
