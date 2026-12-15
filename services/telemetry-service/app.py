"""telemetry-service: показания датчиков (температура, влажность, освещённость, движение).

Принимает показания от любого источника (датчик, симулятор, ручной ввод), хранит историю и
последний снимок, публикует событие telemetry.reading-recorded.{source}.
Контракт: api/telemetry-service.yaml. Хранилище: SQLite (в проекте: PostgreSQL + Redis для снимка;
здесь снимок лежит в таблице snapshots).
"""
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

from flask import jsonify  # noqa: E402

from smarthome_common.app_factory import make_app  # noqa: E402
from smarthome_common.auth import HomeAccess, current_user_id  # noqa: E402
from smarthome_common.clock import Clock, iso  # noqa: E402
from smarthome_common.db import Database  # noqa: E402
from smarthome_common.events import BrokerClient, EventConsumer, make_event, subscribe_in_background  # noqa: E402
from smarthome_common.idempotency import Idempotency, json_response, run_idempotent  # noqa: E402
from smarthome_common.problem import ApiError, not_found  # noqa: E402
from smarthome_common.validation import (Fields, datetime_arg, idempotency_key, json_body, page_args,  # noqa: E402
                                         page_body, parse_uuid)

log = logging.getLogger("telemetry")
SOURCES = ("sensor", "simulation", "manual")
METRICS = ("temperature", "humidity", "light", "motion")

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (id TEXT PRIMARY KEY, home_id TEXT NOT NULL, source TEXT NOT NULL,
    occurred_at TEXT NOT NULL, temperature REAL, humidity REAL, light INTEGER, motion INTEGER);
CREATE INDEX IF NOT EXISTS idx_readings_home_time ON readings (home_id, occurred_at);
CREATE TABLE IF NOT EXISTS snapshots (home_id TEXT PRIMARY KEY, temperature REAL, humidity REAL,
    light INTEGER, motion INTEGER, updated_at TEXT NOT NULL);
"""


def metrics_json(row: dict) -> dict:
    """Только те метрики, которые есть (отсутствующие в ответ не попадают)."""
    out = {}
    for m in METRICS:
        if row.get(m) is not None:
            out[m] = bool(row[m]) if m == "motion" else row[m]
    return out


def reading_json(r: dict) -> dict:
    return {"id": r["id"], "homeId": r["home_id"], "source": r["source"], "occurredAt": r["occurred_at"],
            **metrics_json(r)}


def snapshot_json(r: dict) -> dict:
    return {"homeId": r["home_id"], **metrics_json(r), "updatedAt": r["updated_at"]}


def create_app(overrides: dict | None = None):
    cfg = {"port": int(os.environ.get("PORT", 8003)), "db_path": os.environ.get("DB_PATH", ":memory:"),
           "broker_url": os.environ.get("BROKER_URL", "http://localhost:8090"),
           "self_url": os.environ.get("SELF_URL", "http://localhost:8003"), "clock": None}
    cfg.update(overrides or {})

    app = make_app("telemetry-service")
    clock = cfg["clock"] or Clock()
    db = Database(cfg["db_path"])
    db.executescript(SCHEMA)
    idem, access = Idempotency(db, clock), HomeAccess(db)
    broker = BrokerClient(cfg["broker_url"])
    stop_event = threading.Event()

    # ---------------------------------------------------------------- события home.*
    def on_event(routing_key: str, envelope: dict):
        p = envelope["payload"]
        if routing_key == "home.home-created":
            access.add(p["homeId"], p["ownerId"], p["timezone"])
        elif routing_key == "home.home-deleted":
            access.remove(p["homeId"])
            for table in ("readings", "snapshots"):
                db.execute(f"DELETE FROM {table} WHERE home_id=?", (p["homeId"],))

    consumer = EventConsumer(db, on_event)
    consumer.register(app)

    # ---------------------------------------------------------------- публичные эндпоинты
    @app.post("/api/v1/homes/<home_id>/readings")
    def record_reading(home_id):
        user, key, body = current_user_id(), idempotency_key(), json_body()
        home = access.require(parse_uuid(home_id), user)
        f = Fields(body)
        source = f.enum("source", SOURCES)
        occurred = f.datetime("occurredAt") or clock.now()
        values = {
            "temperature": f.number("temperature", -50, 80),
            "humidity": f.number("humidity", 0, 100),
            "light": f.number("light", 0, 100, integer=True),
            "motion": f.boolean("motion"),
        }
        if not f.errors and all(v is None for v in values.values()):
            f.errors.append({"field": "temperature", "message": "Нужна хотя бы одна метрика: "
                             + ", ".join(METRICS)})
        f.check()
        occurred_iso = iso(occurred)

        def work(_):
            row = {"id": str(uuid.uuid4()), "home_id": home["home_id"], "source": source,
                   "occurred_at": occurred_iso, **{k: (int(v) if k == "motion" and v is not None else v)
                                                   for k, v in values.items()}}
            db.execute("INSERT INTO readings VALUES (:id,:home_id,:source,:occurred_at,:temperature,:humidity,"
                       ":light,:motion)", row)
            snap = db.one("SELECT * FROM snapshots WHERE home_id=?", (home["home_id"],))
            if snap is None:
                db.execute("INSERT INTO snapshots VALUES (:home_id,:temperature,:humidity,:light,:motion,:occurred_at)", row)
            elif occurred_iso >= snap["updated_at"]:  # запоздавшее показание в снимок не попадает
                for m in METRICS:
                    if row[m] is not None:
                        db.execute(f"UPDATE snapshots SET {m}=? WHERE home_id=?", (row[m], home["home_id"]))
                db.execute("UPDATE snapshots SET updated_at=? WHERE home_id=?", (occurred_iso, home["home_id"]))
            return 201, reading_json(row)

        status, resp, replayed = run_idempotent(idem, key, f"reading:{home['home_id']}", body, work)
        if not replayed:
            # Публикация после фиксации, без outbox: потеря одного показания допустима (придёт следующее)
            envelope = make_event("telemetry.reading-recorded", {"readingId": resp["id"],
                                                                 "homeId": home["home_id"],
                                                                 "source": source, **metrics_json(resp)},
                                  clock=clock, occurred_at=occurred)
            try:
                broker.publish(f"telemetry.reading-recorded.{source}", envelope)
            except Exception as exc:  # noqa: BLE001
                log.warning("событие показания не отправлено (%s): %s", resp["id"], exc.__class__.__name__)
        return json_response(status, resp, replayed)

    @app.get("/api/v1/homes/<home_id>/readings")
    def list_readings(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        page, size = page_args()
        start, end = datetime_arg("from"), datetime_arg("to")
        where, params = "home_id=?", [home["home_id"]]
        if start:
            where += " AND occurred_at>=?"
            params.append(iso(start))
        if end:
            where += " AND occurred_at<=?"
            params.append(iso(end))
        total = db.one(f"SELECT COUNT(*) AS n FROM readings WHERE {where}", params)["n"]
        rows = db.query(f"SELECT * FROM readings WHERE {where} ORDER BY occurred_at DESC, id LIMIT ? OFFSET ?",
                        params + [size, (page - 1) * size])
        return jsonify(page_body([reading_json(r) for r in rows], page, size, total))

    def latest(home_id: str):
        snap = db.one("SELECT * FROM snapshots WHERE home_id=?", (home_id,))
        if not snap:
            raise not_found("Показаний этого дома ещё нет")
        return jsonify(snapshot_json(snap))

    @app.get("/api/v1/homes/<home_id>/readings/latest")
    def latest_public(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        return latest(home["home_id"])

    # ---------------------------------------------------------------- internal
    @app.get("/internal/v1/homes/<home_id>/readings/latest")
    def latest_internal(home_id):
        return latest(parse_uuid(home_id))

    def start():
        subscribe_in_background(broker, "telemetry.home-events", cfg["self_url"],
                                ["home.home-created", "home.home-deleted"], stop_event)

    app.extensions["svc"] = SimpleNamespace(db=db, consumer=consumer, start=start, stop=stop_event.set,
                                            config=cfg, access=access)
    return app


if __name__ == "__main__":
    application = create_app()
    application.extensions["svc"].start()
    application.run(host="0.0.0.0", port=application.extensions["svc"].config["port"], threaded=True)
