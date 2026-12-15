"""automation-service: исполнение правил, таймеры, команды устройствам.

Контракт: api/automation-service.yaml. Хранилище: SQLite (в проекте: PostgreSQL automation_db).
"""
import logging
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

_here = Path(__file__).resolve()
for _c in (_here.parents[1] / "common", _here.parents[2] / "services" / "common"):
    if (_c / "smarthome_common").is_dir():
        sys.path.insert(0, str(_c))
        break
sys.path.insert(0, str(_here.parent))

from flask import jsonify  # noqa: E402

from automation_engine import AutomationEngine  # noqa: E402
from smarthome_common.app_factory import make_app  # noqa: E402
from smarthome_common.auth import HomeAccess, current_user_id  # noqa: E402
from smarthome_common.clients import CircuitBreaker, ServiceClient  # noqa: E402
from smarthome_common.clock import Clock, iso, parse_iso  # noqa: E402
from smarthome_common.db import Database  # noqa: E402
from smarthome_common.events import BrokerClient, EventConsumer, Outbox, subscribe_in_background  # noqa: E402
from smarthome_common.validation import page_args, page_body, parse_uuid  # noqa: E402

log = logging.getLogger("automation")

BINDINGS = ["telemetry.reading-recorded.*", "rules.rule-created", "rules.rule-deleted",
            "home.home-created", "home.home-deleted"]


def create_app(overrides: dict | None = None):
    env = os.environ
    cfg = {"port": int(env.get("PORT", 8004)), "db_path": env.get("DB_PATH", ":memory:"),
           "broker_url": env.get("BROKER_URL", "http://localhost:8090"),
           "home_url": env.get("HOME_URL", "http://localhost:8001"),
           "rules_url": env.get("RULES_URL", "http://localhost:8002"),
           "telemetry_url": env.get("TELEMETRY_URL", "http://localhost:8003"),
           "self_url": env.get("SELF_URL", "http://localhost:8004"),
           "home_timeout": float(env.get("HOME_TIMEOUT", 3.0)),
           "retry_base_delay": float(env.get("RETRY_BASE_DELAY", 0.5)),
           "tick_interval": float(env.get("TIMER_TICK", 5)), "eval_interval": float(env.get("EVAL_INTERVAL", 60)),
           "pending_recovery_seconds": float(env.get("PENDING_RECOVERY_SECONDS", 10)),
           "expiry_alert_seconds": float(env.get("EXPIRY_ALERT_SECONDS", 300)),
           "extend_event_interval": float(env.get("EXTEND_EVENT_INTERVAL", 60)),
           "snapshot_max_age": float(env.get("SNAPSHOT_MAX_AGE", 120)),
           "outbox_interval": 1.0, "workers": 4, "clock": None}
    cfg.update(overrides or {})

    app = make_app("automation-service")
    clock = cfg["clock"] or Clock()
    db = Database(cfg["db_path"])
    access = HomeAccess(db)
    broker = BrokerClient(cfg["broker_url"])
    outbox = Outbox(db, broker, interval=cfg["outbox_interval"])
    engine = AutomationEngine(
        db=db, clock=clock, outbox=outbox, access=access, cfg=cfg,
        home=ServiceClient(cfg["home_url"], timeout=cfg["home_timeout"], retries=3, base_delay=cfg["retry_base_delay"],
                           breaker=CircuitBreaker(clock=clock)),
        rules=ServiceClient(cfg["rules_url"], timeout=1.5, retries=0),
        telemetry=ServiceClient(cfg["telemetry_url"], timeout=1.5, retries=0))
    consumer = EventConsumer(db, engine.on_event, transactional=False)
    consumer.register(app)
    stop_event = threading.Event()

    # ---------------------------------------------------------------- публичные эндпоинты (только чтение)
    @app.get("/api/v1/homes/<home_id>/timers")
    def list_timers(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        page, size = page_args()
        now = clock.now()
        total = db.one("SELECT COUNT(*) AS n FROM timers WHERE home_id=?", (home["home_id"],))["n"]
        rows = db.query("SELECT * FROM timers WHERE home_id=? ORDER BY ends_at, id LIMIT ? OFFSET ?",
                        (home["home_id"], size, (page - 1) * size))
        items = [{"id": t["id"], "deviceId": t["device_id"], "ruleId": t["rule_id"], "action": t["action"],
                  "durationMinutes": t["duration_minutes"], "startedAt": t["started_at"], "endsAt": t["ends_at"],
                  "remainingSeconds": max(0, int((parse_iso(t["ends_at"]) - now).total_seconds())),
                  "status": t["status"]} for t in rows]
        return jsonify(page_body(items, page, size, total))

    @app.get("/api/v1/homes/<home_id>/active-actions")
    def list_active_actions(home_id):
        home = access.require(parse_uuid(home_id), current_user_id())
        page, size = page_args()
        total = db.one("SELECT COUNT(*) AS n FROM active_actions WHERE home_id=?", (home["home_id"],))["n"]
        rows = db.query("SELECT * FROM active_actions WHERE home_id=? ORDER BY device_id LIMIT ? OFFSET ?",
                        (home["home_id"], size, (page - 1) * size))
        items = [{"deviceId": a["device_id"], "action": a["action"], "ruleId": a["rule_id"], "status": a["status"],
                  "updatedAt": a["updated_at"]} for a in rows]
        return jsonify(page_body(items, page, size, total))

    # ---------------------------------------------------------------- фон
    def scheduler():
        import time
        last_eval = time.monotonic()
        while not stop_event.wait(cfg["tick_interval"]):
            try:
                engine.tick()
                if time.monotonic() - last_eval >= cfg["eval_interval"]:
                    engine.evaluate_all()
                    last_eval = time.monotonic()
            except Exception:  # noqa: BLE001
                log.exception("ошибка планировщика")

    def start():
        outbox.start()
        subscribe_in_background(broker, "automation.events", cfg["self_url"], BINDINGS, stop_event)
        threading.Thread(target=scheduler, name="scheduler", daemon=True).start()

    def stop():
        stop_event.set()
        outbox.stop()

    app.extensions["svc"] = SimpleNamespace(db=db, engine=engine, outbox=outbox, consumer=consumer, start=start,
                                            stop=stop, config=cfg, access=access)
    return app


if __name__ == "__main__":
    application = create_app()
    application.extensions["svc"].start()
    application.run(host="0.0.0.0", port=application.extensions["svc"].config["port"], threaded=True)
