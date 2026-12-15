"""rules-service: правила автоматизации, проверка дубликатов и конфликтов.

Контракт: api/rules-service.yaml. Хранилище: SQLite (в проекте: PostgreSQL rules_db).
"""
import json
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
sys.path.insert(0, str(_here.parent))

from flask import jsonify  # noqa: E402

import rules_engine  # noqa: E402
from smarthome_common.app_factory import make_app  # noqa: E402
from smarthome_common.auth import HomeAccess, current_user_id  # noqa: E402
from smarthome_common.clients import CircuitBreaker, DependencyError, ServiceClient  # noqa: E402
from smarthome_common.clock import Clock, iso  # noqa: E402
from smarthome_common.conditions import parse_condition  # noqa: E402
from smarthome_common.db import Database  # noqa: E402
from smarthome_common.events import (BrokerClient, EventConsumer, Outbox, make_event,  # noqa: E402
                                     subscribe_in_background)
from smarthome_common.idempotency import Idempotency, json_response, run_idempotent  # noqa: E402
from smarthome_common.problem import ApiError, conflict, not_found, unavailable  # noqa: E402
from smarthome_common.validation import (Fields, idempotency_key, json_body, page_args, page_body,  # noqa: E402
                                         parse_uuid)

ACTIONS = ("turn_on", "turn_off")
TIMES_OF_DAY = ("morning", "day", "evening", "night")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (id TEXT PRIMARY KEY, home_id TEXT NOT NULL, device_id TEXT NOT NULL,
    action TEXT NOT NULL, conditions TEXT NOT NULL, timer_minutes INTEGER, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_rules_home ON rules (home_id);
"""


def rule_json(r: dict) -> dict:
    out = {"id": r["id"], "homeId": r["home_id"], "deviceId": r["device_id"], "action": r["action"],
           "conditions": json.loads(r["conditions"]) if isinstance(r["conditions"], str) else r["conditions"]}
    if r["timer_minutes"] is not None:
        out["timerMinutes"] = r["timer_minutes"]
    out["createdAt"] = r["created_at"]
    return out


def parse_conditions(f: Fields) -> dict:
    """Проверка объекта conditions: известные ключи, корректные операторы и значения."""
    raw = f.body.get("conditions")
    if not isinstance(raw, dict):
        f.errors.append({"field": "conditions", "message": "Ожидается объект с условиями"})
        return {}
    out = {}
    for key, value in raw.items():
        if key in rules_engine.NUMERIC_KEYS:
            try:
                parse_condition(value)
                out[key] = str(value).replace(" ", "")
            except ValueError:
                f.errors.append({"field": f"conditions.{key}", "message": 'Ожидается оператор и число, например ">25"'})
        elif key == "timeOfDay":
            if value in TIMES_OF_DAY:
                out[key] = value
            else:
                f.errors.append({"field": "conditions.timeOfDay", "message": f"Допустимо: {', '.join(TIMES_OF_DAY)}"})
        elif key == "motion":
            if isinstance(value, bool):
                out[key] = value
            else:
                f.errors.append({"field": "conditions.motion", "message": "Ожидается true или false"})
        else:
            f.errors.append({"field": f"conditions.{key}", "message": "Неизвестное условие"})
    return out


def create_app(overrides: dict | None = None):
    cfg = {"port": int(os.environ.get("PORT", 8002)), "db_path": os.environ.get("DB_PATH", ":memory:"),
           "broker_url": os.environ.get("BROKER_URL", "http://localhost:8090"),
           "home_url": os.environ.get("HOME_URL", "http://localhost:8001"),
           "self_url": os.environ.get("SELF_URL", "http://localhost:8002"),
           "retry_base_delay": float(os.environ.get("RETRY_BASE_DELAY", 0.5)),
           "home_timeout": float(os.environ.get("HOME_TIMEOUT", 3.0)), "outbox_interval": 1.0, "clock": None}
    cfg.update(overrides or {})

    app = make_app("rules-service")
    clock = cfg["clock"] or Clock()
    db = Database(cfg["db_path"])
    db.executescript(SCHEMA)
    idem, access = Idempotency(db, clock), HomeAccess(db)
    broker = BrokerClient(cfg["broker_url"])
    outbox = Outbox(db, broker, interval=cfg["outbox_interval"])
    home_client = ServiceClient(cfg["home_url"], timeout=cfg["home_timeout"], retries=2,
                                base_delay=cfg["retry_base_delay"], breaker=CircuitBreaker())
    stop_event = threading.Event()

    def home_rules(home_id: str) -> list[dict]:
        return [rule_json(r) for r in db.query("SELECT * FROM rules WHERE home_id=? ORDER BY rowid", (home_id,))]

    def delete_rule(rule: dict, reason: str):
        db.execute("DELETE FROM rules WHERE id=?", (rule["id"],))
        outbox.add("rules.rule-deleted", make_event(
            "rules.rule-deleted", {"homeId": rule["homeId"], "ruleId": rule["id"], "reason": reason}, clock=clock))

    # ---------------------------------------------------------------- события home.*
    def on_event(routing_key: str, envelope: dict):
        p = envelope["payload"]
        if routing_key == "home.home-created":
            access.add(p["homeId"], p["ownerId"], p["timezone"])
        elif routing_key == "home.home-deleted":
            db.execute("DELETE FROM rules WHERE home_id=?", (p["homeId"],))
            access.remove(p["homeId"])
        elif routing_key == "home.device-removed":
            for r in db.query("SELECT * FROM rules WHERE device_id=?", (p["deviceId"],)):
                delete_rule(rule_json(r), "device_removed")

    consumer = EventConsumer(db, on_event)
    consumer.register(app)

    # ---------------------------------------------------------------- правила
    @app.get("/api/v1/homes/<home_id>/rules")
    def list_rules(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        page, size = page_args()
        rules = home_rules(home["home_id"])
        return jsonify(page_body(rules[(page - 1) * size: page * size], page, size, len(rules)))

    @app.post("/api/v1/homes/<home_id>/rules")
    def create_rule(home_id):
        user, key, body = current_user_id(), idempotency_key(), json_body()
        home = access.require(parse_uuid(home_id), user)
        f = Fields(body)
        device_id, action = f.uuid("deviceId"), f.enum("action", ACTIONS)
        conditions = parse_conditions(f)
        timer = f.number("timerMinutes", 1, 10080, integer=True)
        on_conflict = f.enum("onConflict", ("reject", "replace"), required=False, default="reject")
        f.check()

        def check_device():
            """Синхронный вызов home-service: устройство должно существовать в этом доме."""
            try:
                r = home_client.request("GET", f"/internal/v1/homes/{home['home_id']}/devices/{device_id}")
            except DependencyError as exc:
                raise unavailable(f"home-service недоступен ({exc.reason})")
            if r.status_code == 404:
                raise not_found("Устройство не найдено в этом доме")
            if r.status_code != 200:
                raise unavailable(f"home-service ответил {r.status_code}")

        def work(_):
            new = {"deviceId": device_id, "action": action, "conditions": conditions, "timerMinutes": timer}
            existing = home_rules(home["home_id"])
            if any(rules_engine.rules_equal(r, new) for r in existing):
                raise conflict("duplicate-rule", "Дубликат правила", "Такое правило уже существует")
            clashing = [r for r in existing if rules_engine.rules_conflict(r, new)]
            if clashing and on_conflict == "reject":
                raise conflict("rule-conflict", "Конфликт правил",
                               "Новое правило может сработать одновременно с правилом, дающим противоположное "
                               "действие для того же устройства",
                               conflictingRuleIds=[r["id"] for r in clashing])
            for r in clashing:  # onConflict = replace: удаляем конфликтующие правила
                delete_rule(r, "replaced")
            row = {"id": str(uuid.uuid4()), "home_id": home["home_id"], "device_id": device_id, "action": action,
                   "conditions": json.dumps(conditions, ensure_ascii=False), "timer_minutes": timer,
                   "created_at": iso(clock.now())}
            db.execute("INSERT INTO rules VALUES (:id,:home_id,:device_id,:action,:conditions,:timer_minutes,:created_at)", row)
            rule = rule_json(row)
            outbox.add("rules.rule-created", make_event("rules.rule-created", {"rule": rule}, clock=clock))
            return 201, {"rule": rule, "replacedRuleIds": [r["id"] for r in clashing]}

        status, resp, replayed = run_idempotent(idem, key, f"create-rule:{home['home_id']}", body, work,
                                                prepare=check_device)
        return json_response(status, resp, replayed)

    def find_rule(home_id, rule_id, user) -> dict:
        home = access.require(parse_uuid(home_id), user)
        row = db.one("SELECT * FROM rules WHERE id=? AND home_id=?", (parse_uuid(rule_id), home["home_id"]))
        if not row:
            raise not_found("Правило не найдено")
        return rule_json(row)

    @app.get("/api/v1/homes/<home_id>/rules/<rule_id>")
    def get_rule(home_id, rule_id):
        return jsonify(find_rule(home_id, rule_id, current_user_id()))

    @app.delete("/api/v1/homes/<home_id>/rules/<rule_id>")
    def remove_rule(home_id, rule_id):
        rule = find_rule(home_id, rule_id, current_user_id())
        with db.transaction():
            delete_rule(rule, "deleted_by_user")
        return "", 204

    # ---------------------------------------------------------------- конфликты
    @app.get("/api/v1/homes/<home_id>/rules/conflicts")
    def list_conflicts(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        page, size = page_args()
        rules = home_rules(home["home_id"])
        items = [{"ruleAId": rules[i]["id"], "ruleBId": rules[j]["id"], "conditions": labels}
                 for i, j, labels in rules_engine.find_conflicts(rules)]
        return jsonify(page_body(items[(page - 1) * size: page * size], page, size, len(items)))

    @app.post("/api/v1/homes/<home_id>/rules/conflicts/resolutions")
    def resolve_conflicts(home_id):
        user, key, body = current_user_id(), idempotency_key(), json_body()
        home = access.require(parse_uuid(home_id), user)
        items, errors = body.get("resolutions"), []
        if not isinstance(items, list) or not items:
            raise ApiError(422, "validation-error", "Ошибка валидации", "Некорректные поля: resolutions",
                           errors=[{"field": "resolutions", "message": "Ожидается непустой список"}])
        parsed = []
        for i, item in enumerate(items):
            fi = Fields(item if isinstance(item, dict) else {})
            a, b = fi.uuid("ruleAId"), fi.uuid("ruleBId")
            keep_a, keep_b = fi.boolean("keepA", required=True), fi.boolean("keepB", required=True)
            errors += [{"field": f"resolutions[{i}].{e['field']}", "message": e["message"]} for e in fi.errors]
            parsed.append((a, b, keep_a, keep_b))
        if errors:
            raise ApiError(422, "validation-error", "Ошибка валидации", "Некорректные поля: resolutions", errors=errors)

        def work(_):
            removed: list[str] = []
            for a_id, b_id, keep_a, keep_b in parsed:
                if a_id in removed or b_id in removed:
                    continue  # пара уже разрешена удалением одного из правил
                a = db.one("SELECT * FROM rules WHERE id=? AND home_id=?", (a_id, home["home_id"]))
                b = db.one("SELECT * FROM rules WHERE id=? AND home_id=?", (b_id, home["home_id"]))
                if not a or not b:
                    raise not_found("Правило из пары не найдено")
                if not rules_engine.rules_conflict(rule_json(a), rule_json(b)):
                    raise conflict("not-a-conflict", "Не конфликт", "Эти правила не конфликтуют")
                for rule_row, keep in ((a, keep_a), (b, keep_b)):
                    if not keep and rule_row["id"] not in removed:
                        delete_rule(rule_json(rule_row), "conflict_resolution")
                        removed.append(rule_row["id"])
            if removed:
                outbox.add("rules.conflicts-resolved", make_event(
                    "rules.conflicts-resolved", {"homeId": home["home_id"], "removedRuleIds": removed}, clock=clock))
            return 200, {"removedRuleIds": removed}

        status, resp, replayed = run_idempotent(idem, key, f"resolve:{home['home_id']}", body, work)
        return json_response(status, resp, replayed)

    # ---------------------------------------------------------------- internal
    @app.get("/internal/v1/homes/<home_id>/rules")
    def list_rules_internal(home_id):
        home_id = parse_uuid(home_id)
        page, size = page_args()
        rules = home_rules(home_id)
        return jsonify(page_body(rules[(page - 1) * size: page * size], page, size, len(rules)))

    def start():
        outbox.start()
        subscribe_in_background(broker, "rules.home-events", cfg["self_url"],
                                ["home.device-removed", "home.home-created", "home.home-deleted"], stop_event)

    def stop():
        stop_event.set()
        outbox.stop()

    app.extensions["svc"] = SimpleNamespace(db=db, outbox=outbox, consumer=consumer, start=start, stop=stop,
                                            config=cfg, access=access)
    return app


if __name__ == "__main__":
    application = create_app()
    application.extensions["svc"].start()
    application.run(host="0.0.0.0", port=application.extensions["svc"].config["port"], threaded=True)
