"""home-service: дома и устройства, выполнение команд «включить / выключить».

Контракт: api/home-service.yaml. Хранилище: SQLite (в проекте: PostgreSQL home_db).
"""
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_here = Path(__file__).resolve()
for _c in (_here.parents[1] / "common", _here.parents[2] / "services" / "common"):
    if (_c / "smarthome_common").is_dir():
        sys.path.insert(0, str(_c))
        break

from flask import jsonify, request  # noqa: E402

from smarthome_common.app_factory import make_app  # noqa: E402
from smarthome_common.auth import current_user_id  # noqa: E402
from smarthome_common.clock import Clock, iso  # noqa: E402
from smarthome_common.db import Database  # noqa: E402
from smarthome_common.events import BrokerClient, Outbox, make_event  # noqa: E402
from smarthome_common.idempotency import Idempotency, json_response, run_idempotent  # noqa: E402
from smarthome_common.problem import ApiError, forbidden, not_found  # noqa: E402
from smarthome_common.validation import (Fields, idempotency_key, json_body, page_args, page_body,  # noqa: E402
                                         parse_uuid)

DEVICE_TYPES = ("air_conditioner", "heater", "lighting", "fan", "alarm")
ACTIONS = ("turn_on", "turn_off")
STATE_FOR = {"turn_on": "on", "turn_off": "off"}
FAULT_MODES = ("none", "unavailable", "slow", "apply_then_fail_once")

SCHEMA = """
CREATE TABLE IF NOT EXISTS homes (id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_id TEXT NOT NULL,
    timezone TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, home_id TEXT NOT NULL, type TEXT NOT NULL,
    name TEXT NOT NULL, state TEXT NOT NULL, state_changed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS commands (command_id TEXT PRIMARY KEY, device_id TEXT NOT NULL,
    action TEXT NOT NULL, changed INTEGER NOT NULL, executed_at TEXT NOT NULL);
"""


def home_json(r):
    return {"id": r["id"], "name": r["name"], "ownerId": r["owner_id"], "timezone": r["timezone"],
            "createdAt": r["created_at"]}


def device_json(r):
    return {"id": r["id"], "homeId": r["home_id"], "type": r["type"], "name": r["name"], "state": r["state"],
            "stateChangedAt": r["state_changed_at"]}


def create_app(overrides: dict | None = None):
    cfg = {"port": int(os.environ.get("PORT", 8001)), "db_path": os.environ.get("DB_PATH", ":memory:"),
           "broker_url": os.environ.get("BROKER_URL", "http://localhost:8090"),
           "enable_faults": os.environ.get("ENABLE_FAULTS", "1") == "1", "outbox_interval": 1.0, "clock": None}
    cfg.update(overrides or {})

    app = make_app("home-service")
    clock = cfg["clock"] or Clock()
    db = Database(cfg["db_path"])
    db.executescript(SCHEMA)
    idem = Idempotency(db, clock)
    outbox = Outbox(db, BrokerClient(cfg["broker_url"]), interval=cfg["outbox_interval"])
    faults = {"mode": "none", "delay": 0.0}

    def owned_home(home_id: str, user: str) -> dict:
        home = db.one("SELECT * FROM homes WHERE id=?", (parse_uuid(home_id),))
        if not home:
            raise not_found("Дом не найден")
        if home["owner_id"] != user:
            raise forbidden()
        return home

    # ---------------------------------------------------------------- дома
    @app.post("/api/v1/homes")
    def create_home():
        user, key, body = current_user_id(), idempotency_key(), json_body()
        f = Fields(body)
        name, tz = f.string("name"), f.string("timezone", max_len=64)
        f.check()
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise ApiError(422, "validation-error", "Ошибка валидации", "Некорректные поля: timezone",
                           errors=[{"field": "timezone", "message": "Ожидается часовой пояс IANA, например Europe/Berlin"}])

        def work(_):
            home = {"id": str(uuid.uuid4()), "name": name, "owner_id": user, "timezone": tz,
                    "created_at": iso(clock.now())}
            db.execute("INSERT INTO homes VALUES (:id,:name,:owner_id,:timezone,:created_at)", home)
            outbox.add("home.home-created", make_event(
                "home.home-created", {"homeId": home["id"], "ownerId": user, "timezone": tz}, clock=clock))
            return 201, home_json(home)

        status, resp, replayed = run_idempotent(idem, key, f"create-home:{user}", body, work)
        return json_response(status, resp, replayed)

    @app.get("/api/v1/homes")
    def list_homes():
        user = current_user_id()
        page, size = page_args()
        total = db.one("SELECT COUNT(*) AS n FROM homes WHERE owner_id=?", (user,))["n"]
        rows = db.query("SELECT * FROM homes WHERE owner_id=? ORDER BY created_at, id LIMIT ? OFFSET ?",
                        (user, size, (page - 1) * size))
        return jsonify(page_body([home_json(r) for r in rows], page, size, total))

    @app.get("/api/v1/homes/<home_id>")
    def get_home(home_id):
        return jsonify(home_json(owned_home(home_id, current_user_id())))

    @app.delete("/api/v1/homes/<home_id>")
    def delete_home(home_id):
        home = owned_home(home_id, current_user_id())
        with db.transaction():
            db.execute("DELETE FROM commands WHERE device_id IN (SELECT id FROM devices WHERE home_id=?)", (home["id"],))
            db.execute("DELETE FROM devices WHERE home_id=?", (home["id"],))
            db.execute("DELETE FROM homes WHERE id=?", (home["id"],))
            outbox.add("home.home-deleted", make_event("home.home-deleted", {"homeId": home["id"]}, clock=clock))
        return "", 204

    # ---------------------------------------------------------------- устройства
    @app.get("/api/v1/homes/<home_id>/devices")
    def list_devices(home_id):
        home = owned_home(home_id, current_user_id())
        page, size = page_args()
        dtype = request.args.get("type")
        if dtype is not None and dtype not in DEVICE_TYPES:
            raise ApiError(400, "bad-request", "Некорректный запрос", "Неизвестный тип устройства в параметре type")
        where, params = "home_id=?", [home["id"]]
        if dtype:
            where += " AND type=?"
            params.append(dtype)
        total = db.one(f"SELECT COUNT(*) AS n FROM devices WHERE {where}", params)["n"]
        rows = db.query(f"SELECT * FROM devices WHERE {where} ORDER BY name, id LIMIT ? OFFSET ?",
                        params + [size, (page - 1) * size])
        return jsonify(page_body([device_json(r) for r in rows], page, size, total))

    @app.post("/api/v1/homes/<home_id>/devices")
    def add_device(home_id):
        user, key, body = current_user_id(), idempotency_key(), json_body()
        home = owned_home(home_id, user)
        f = Fields(body)
        dtype, name = f.enum("type", DEVICE_TYPES), f.string("name")
        f.check()

        def work(_):
            now = iso(clock.now())
            dev = {"id": str(uuid.uuid4()), "home_id": home["id"], "type": dtype, "name": name, "state": "off",
                   "state_changed_at": now}
            db.execute("INSERT INTO devices VALUES (:id,:home_id,:type,:name,:state,:state_changed_at)", dev)
            return 201, device_json(dev)

        status, resp, replayed = run_idempotent(idem, key, f"add-device:{home['id']}", body, work)
        return json_response(status, resp, replayed)

    def find_device(home_id, device_id, user):
        home = owned_home(home_id, user)
        dev = db.one("SELECT * FROM devices WHERE id=? AND home_id=?", (parse_uuid(device_id), home["id"]))
        if not dev:
            raise not_found("Устройство не найдено")
        return dev

    @app.get("/api/v1/homes/<home_id>/devices/<device_id>")
    def get_device(home_id, device_id):
        return jsonify(device_json(find_device(home_id, device_id, current_user_id())))

    @app.delete("/api/v1/homes/<home_id>/devices/<device_id>")
    def remove_device(home_id, device_id):
        dev = find_device(home_id, device_id, current_user_id())
        with db.transaction():
            db.execute("DELETE FROM devices WHERE id=?", (dev["id"],))
            outbox.add("home.device-removed", make_event(
                "home.device-removed", {"homeId": dev["home_id"], "deviceId": dev["id"]}, clock=clock))
        return "", 204

    # ---------------------------------------------------------------- internal
    @app.get("/internal/v1/homes/<home_id>/devices/<device_id>")
    def get_device_internal(home_id, device_id):
        dev = db.one("SELECT * FROM devices WHERE id=? AND home_id=?", (parse_uuid(device_id), parse_uuid(home_id)))
        if not dev:
            raise not_found("Устройство не найдено в этом доме")
        return jsonify(device_json(dev))

    @app.post("/internal/v1/devices/<device_id>/commands")
    def execute_command(device_id):
        """Идемпотентная команда: Idempotency-Key = commandId. Повтор возвращает сохранённый результат."""
        device_id = parse_uuid(device_id)
        key, body = idempotency_key(), json_body()
        f = Fields(body)
        action = f.enum("action", ACTIONS)
        f.check()
        if faults["mode"] == "unavailable":
            raise ApiError(503, "dependency-unavailable", "Сервис временно недоступен", "Имитация отказа (ENABLE_FAULTS)")
        if faults["mode"] == "slow":
            time.sleep(faults["delay"])

        def work(_):
            dev = db.one("SELECT * FROM devices WHERE id=?", (device_id,))
            if not dev:
                raise not_found("Устройство не найдено")
            target = STATE_FOR[action]
            changed = dev["state"] != target
            changed_at = dev["state_changed_at"]
            if changed:
                changed_at = iso(clock.now())
                db.execute("UPDATE devices SET state=?, state_changed_at=? WHERE id=?", (target, changed_at, device_id))
                outbox.add("home.device-state-changed", make_event("home.device-state-changed", {
                    "homeId": dev["home_id"], "deviceId": device_id, "deviceType": dev["type"],
                    "deviceName": dev["name"], "previousState": dev["state"], "state": target,
                    "commandId": key}, clock=clock))
            db.execute("INSERT INTO commands VALUES (?,?,?,?,?)",
                       (key, device_id, action, int(changed), iso(clock.now())))  # аудит команд
            return 200, {"deviceId": device_id, "state": target, "changed": changed, "changedAt": changed_at}

        status, resp, replayed = run_idempotent(idem, key, f"command:{device_id}", body, work)
        if faults["mode"] == "apply_then_fail_once" and not replayed:
            faults["mode"] = "none"  # команда выполнена, но ответ «теряется»: следующий повтор получит сохранённый результат
            raise ApiError(503, "dependency-unavailable", "Сервис временно недоступен", "Имитация потери ответа")
        return json_response(status, resp, replayed)

    # ---------------------------------------------------------------- имитация отказов (только для проверки)
    @app.route("/internal/v1/_faults", methods=["GET", "POST"])
    def faults_endpoint():
        """Не входит в контракт: включает имитацию сбоев для демонстрации сценария с компенсацией."""
        if not cfg["enable_faults"]:
            raise not_found()
        if request.method == "POST":
            body = json_body()
            f = Fields(body)
            mode = f.enum("mode", FAULT_MODES)
            delay = f.number("delaySeconds", 0, 60) or 0.0
            f.check()
            faults.update(mode=mode, delay=float(delay))
        return jsonify({"mode": faults["mode"], "delaySeconds": faults["delay"]})

    app.extensions["svc"] = SimpleNamespace(db=db, outbox=outbox, faults=faults, start=outbox.start,
                                            stop=outbox.stop, config=cfg)
    return app


if __name__ == "__main__":
    application = create_app()
    application.extensions["svc"].start()
    application.run(host="0.0.0.0", port=application.extensions["svc"].config["port"], threaded=True)
