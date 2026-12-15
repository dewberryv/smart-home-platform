"""journal-service: журнал действий дома (аналог вкладки «Лог действий» прототипа).

Собирает записи из событий других сервисов. Сам событий не публикует. Хранит не более 1000 записей
на дом, умеет выгружать журнал в текстовый файл и очищать. Контракт: api/journal-service.yaml.
Хранилище: SQLite (в проекте: MongoDB journal_db; запись хранится как документ с произвольным details).
"""
import json
import logging
import os
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

_here = Path(__file__).resolve()
for _c in (_here.parents[1] / "common", _here.parents[2] / "services" / "common"):
    if (_c / "smarthome_common").is_dir():
        sys.path.insert(0, str(_c))
        break

from flask import Response, jsonify, request  # noqa: E402

from smarthome_common.app_factory import make_app  # noqa: E402
from smarthome_common.auth import HomeAccess, current_user_id  # noqa: E402
from smarthome_common.clock import Clock, iso, parse_iso  # noqa: E402
from smarthome_common.db import Database  # noqa: E402
from smarthome_common.events import BrokerClient, EventConsumer, subscribe_in_background  # noqa: E402
from smarthome_common.problem import bad_request  # noqa: E402
from smarthome_common.validation import datetime_arg, page_args, page_body, parse_uuid  # noqa: E402

log = logging.getLogger("journal")
MAX_ENTRIES = 1000
ENTRY_TYPES = ("RULE_CREATED", "RULE_DELETED", "CONFLICTS_RESOLVED", "RULE_FIRED", "TIMER_STARTED",
               "TIMER_EXTENDED", "TIMER_EXPIRED", "COMMAND_FAILED", "DEVICE_STATE_CHANGED", "MANUAL_READING",
               "JOURNAL_CLEARED")
ACTION_RU = {"turn_on": "включить", "turn_off": "выключить"}
STATE_RU = {"on": "включено", "off": "выключено"}
REASON_RU = {"deleted_by_user": "удалено пользователем", "replaced": "заменено новым правилом",
             "conflict_resolution": "удалено при разрешении конфликта", "device_removed": "устройство удалено"}
METRIC_RU = (("temperature", "температура", "°C"), ("humidity", "влажность", "%"),
             ("light", "освещённость", ""), ("motion", "движение", ""))

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (id TEXT PRIMARY KEY, home_id TEXT NOT NULL, type TEXT NOT NULL,
    message TEXT NOT NULL, details TEXT NOT NULL, correlation_id TEXT, occurred_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_entries_home ON entries (home_id, occurred_at);
"""


def short(device_id: str) -> str:
    return f"устройство {device_id[:8]}"


def describe(routing_key: str, p: dict):
    """Событие -> (тип записи, текст) или None, если журнал это событие не фиксирует."""
    if routing_key == "home.device-state-changed":
        return "DEVICE_STATE_CHANGED", (f"Устройство «{p.get('deviceName', p['deviceId'][:8])}»: "
                                        f"{STATE_RU.get(p.get('previousState'), '?')} → {STATE_RU[p['state']]}")
    if routing_key == "rules.rule-created":
        r = p["rule"]
        timer = f", на {r['timerMinutes']} мин." if r.get("timerMinutes") else ""
        return "RULE_CREATED", f"Добавлено правило: {ACTION_RU[r['action']]} {short(r['deviceId'])}{timer}"
    if routing_key == "rules.rule-deleted":
        return "RULE_DELETED", f"Правило удалено ({REASON_RU.get(p['reason'], p['reason'])})"
    if routing_key == "rules.conflicts-resolved":
        return "CONFLICTS_RESOLVED", f"Конфликты разрешены, удалено правил: {len(p['removedRuleIds'])}"
    if routing_key == "automation.rule-fired":
        return "RULE_FIRED", f"Выполнено: {ACTION_RU[p['action']]} {short(p['deviceId'])}"
    if routing_key == "automation.timer-started":
        return "TIMER_STARTED", f"Запущен таймер: {ACTION_RU[p['action']]} {short(p['deviceId'])} на {p['durationMinutes']} мин."
    if routing_key == "automation.timer-extended":
        return "TIMER_EXTENDED", f"Обновлён таймер: {short(p['deviceId'])}, до {p['endsAt']}"
    if routing_key == "automation.timer-expired":
        return "TIMER_EXPIRED", f"Таймер истёк: {ACTION_RU[p['reverseAction']]} {short(p['deviceId'])}"
    if routing_key == "automation.command-failed":
        return "COMMAND_FAILED", (f"Команда не выполнена ({p['reason']}, попыток: {p['attempts']}): "
                                  f"{ACTION_RU[p['action']]} {short(p['deviceId'])}")
    if routing_key == "telemetry.reading-recorded.manual":
        parts = []
        for key, label, unit in METRIC_RU:
            if key in p:
                value = ("есть" if p[key] else "нет") if key == "motion" else f"{p[key]}{unit}"
                parts.append(f"{label} {value}")
        return "MANUAL_READING", "Ручная установка показаний: " + ", ".join(parts)
    return None


def entry_json(r: dict) -> dict:
    out = {"id": r["id"], "homeId": r["home_id"], "type": r["type"], "message": r["message"],
           "details": json.loads(r["details"])}
    if r["correlation_id"]:
        out["correlationId"] = r["correlation_id"]
    out["occurredAt"] = r["occurred_at"]
    return out


def create_app(overrides: dict | None = None):
    env = os.environ
    cfg = {"port": int(env.get("PORT", 8005)), "db_path": env.get("DB_PATH", ":memory:"),
           "broker_url": env.get("BROKER_URL", "http://localhost:8090"),
           "self_url": env.get("SELF_URL", "http://localhost:8005"), "clock": None}
    cfg.update(overrides or {})

    app = make_app("journal-service")
    clock = cfg["clock"] or Clock()
    db = Database(cfg["db_path"])
    db.executescript(SCHEMA)
    access = HomeAccess(db)
    broker = BrokerClient(cfg["broker_url"])
    stop_event = threading.Event()

    def add_entry(home_id, etype, message, details, correlation_id, occurred_at):
        db.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()), home_id, etype, message, json.dumps(details, ensure_ascii=False),
                    correlation_id, occurred_at))
        # не более MAX_ENTRIES последних записей на дом (как в прототипе)
        db.execute("DELETE FROM entries WHERE home_id=? AND rowid NOT IN "
                   "(SELECT rowid FROM entries WHERE home_id=? ORDER BY occurred_at DESC, rowid DESC LIMIT ?)",
                   (home_id, home_id, MAX_ENTRIES))

    def on_event(routing_key: str, envelope: dict):
        p = envelope["payload"]
        if routing_key == "home.home-created":
            access.add(p["homeId"], p["ownerId"], p["timezone"])
        elif routing_key == "home.home-deleted":
            db.execute("DELETE FROM entries WHERE home_id=?", (p["homeId"],))
            access.remove(p["homeId"])
        else:
            described = describe(routing_key, p)
            if described:
                home_id = p.get("homeId") or p["rule"]["homeId"]  # у rules.rule-created дом лежит внутри rule
                add_entry(home_id, *described, {k: v for k, v in p.items() if k != "homeId"},
                          envelope["correlationId"], iso(parse_iso(envelope["occurredAt"])))

    consumer = EventConsumer(db, on_event)
    consumer.register(app)

    @app.get("/api/v1/homes/<home_id>/journal")
    def list_journal(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        page, size = page_args()
        etype = request.args.get("type")
        if etype is not None and etype not in ENTRY_TYPES:
            raise bad_request("Неизвестный тип записи в параметре type")
        where, params = "home_id=?", [home["home_id"]]
        if etype:
            where += " AND type=?"
            params.append(etype)
        for name, op in (("from", ">="), ("to", "<=")):
            value = datetime_arg(name)
            if value:
                where += f" AND occurred_at{op}?"
                params.append(iso(value))
        total = db.one(f"SELECT COUNT(*) AS n FROM entries WHERE {where}", params)["n"]
        rows = db.query(f"SELECT * FROM entries WHERE {where} ORDER BY occurred_at DESC, rowid DESC LIMIT ? OFFSET ?",
                        params + [size, (page - 1) * size])
        return jsonify(page_body([entry_json(r) for r in rows], page, size, total))

    @app.delete("/api/v1/homes/<home_id>/journal")
    def clear_journal(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        with db.transaction():
            db.execute("DELETE FROM entries WHERE home_id=?", (home["home_id"],))
            add_entry(home["home_id"], "JOURNAL_CLEARED", "Журнал очищен", {}, None, iso(clock.now()))
        return "", 204

    @app.get("/api/v1/homes/<home_id>/journal/export")
    def export_journal(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        rows = db.query("SELECT * FROM entries WHERE home_id=? ORDER BY occurred_at, rowid", (home["home_id"],))
        lines = [f"[{parse_iso(r['occurred_at']).strftime('%H:%M:%S')}] {r['message']}" for r in rows]
        name = f"smart_home_log_{clock.now().strftime('%Y%m%d_%H%M%S')}.txt"
        return Response("\n".join(lines) + ("\n" if lines else ""), mimetype="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    def start():
        subscribe_in_background(broker, "journal.events", cfg["self_url"],
                                ["home.#", "rules.#", "automation.#", "telemetry.reading-recorded.manual"], stop_event)

    app.extensions["svc"] = SimpleNamespace(db=db, consumer=consumer, start=start, stop=stop_event.set, config=cfg,
                                            access=access)
    return app


if __name__ == "__main__":
    application = create_app()
    application.extensions["svc"].start()
    application.run(host="0.0.0.0", port=application.extensions["svc"].config["port"], threaded=True)
