"""Тестовый стенд: вся система в одном процессе, но с настоящим HTTP между компонентами.

Поднимает мок-брокер, 5 сервисов и Gateway на свободных портах. У каждого сервиса своя БД (SQLite в памяти).
Клиент общается только через Gateway, как в реальной системе.
"""
import importlib.util
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import requests
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "common"))
os.environ.setdefault("LOG_LEVEL", "ERROR")

from smarthome_common.clock import FakeClock  # noqa: E402
from tests.support.contract import Contract  # noqa: E402


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Lazy:
    """WSGI-обёртка: порт нужен до создания приложения (сервисам нужны адреса друг друга)."""
    app = None

    def __call__(self, environ, start_response):
        return self.app(environ, start_response)


class Server:
    def __init__(self):
        self.lazy = Lazy()
        self.httpd = make_server("127.0.0.1", 0, self.lazy, threaded=True)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()


def wait_until(predicate, timeout: float = 6.0, interval: float = 0.03, message: str = "условие не выполнилось"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval)
    raise AssertionError(f"{message} за {timeout} с")


class System:
    NAMES = ("broker", "home", "rules", "telemetry", "automation", "journal", "gateway")

    def __init__(self, *, home_timeout: float = 1.0, check_contract: bool = True, automation: dict | None = None):
        self.servers = {n: Server() for n in self.NAMES}
        self.url = {n: s.url for n, s in self.servers.items()}
        self.clock = FakeClock()  # часы automation-service: можно «перематывать» время таймеров
        self.contract = Contract() if check_contract else None
        self.session = requests.Session()
        self.home_timeout = home_timeout
        self.automation_overrides = automation or {}
        self.apps = {}

    def start(self):
        s = ROOT / "services"
        broker_mod = load(ROOT / "mocks" / "broker" / "app.py", "t_broker")
        self.broker = broker_mod.Broker(max_attempts=4, base_delay=0.02, offline_delay=0.05, timeout=5)
        common = {"broker_url": self.url["broker"], "outbox_interval": 0.05}
        retry = {"retry_base_delay": 0.01}
        self.apps["broker"] = broker_mod.create_app(self.broker)
        self.apps["home"] = load(s / "home-service" / "app.py", "t_home").create_app(common)
        self.apps["rules"] = load(s / "rules-service" / "app.py", "t_rules").create_app(
            {**common, **retry, "home_url": self.url["home"], "self_url": self.url["rules"]})
        self.apps["telemetry"] = load(s / "telemetry-service" / "app.py", "t_telemetry").create_app(
            {**common, "self_url": self.url["telemetry"]})
        self.apps["automation"] = load(s / "automation-service" / "app.py", "t_automation").create_app(
            {**common, **retry, "home_url": self.url["home"], "rules_url": self.url["rules"],
             "telemetry_url": self.url["telemetry"], "self_url": self.url["automation"], "clock": self.clock,
             "home_timeout": self.home_timeout, "tick_interval": 3600, "eval_interval": 3600,
             "pending_recovery_seconds": 10, "expiry_alert_seconds": 300, "extend_event_interval": 0,
             **self.automation_overrides})
        self.apps["journal"] = load(s / "journal-service" / "app.py", "t_journal").create_app(
            {**common, "self_url": self.url["journal"]})
        self.apps["gateway"] = load(s / "gateway" / "app.py", "t_gateway").create_app(
            {"upstreams": {"home": self.url["home"], "rules": self.url["rules"], "telemetry": self.url["telemetry"],
                           "automation": self.url["automation"], "journal": self.url["journal"]}})
        for name, app in self.apps.items():
            self.servers[name].lazy.app = app
        for name in ("home", "rules", "telemetry", "automation", "journal"):
            self.apps[name].extensions["svc"].start()
        wait_until(lambda: len(self.broker.stats()) == 4, message="сервисы не подписались на брокер")

    def stop(self):
        for name in ("home", "rules", "automation", "telemetry", "journal"):
            self.apps[name].extensions["svc"].stop()
        self.broker.stop()
        for s in self.servers.values():
            s.stop()

    # ------------------------------------------------------------------ удобные обёртки
    def svc(self, name):
        return self.apps[name].extensions["svc"]

    def token(self, username: str) -> str:
        r = self.session.post(self.url["gateway"] + "/dev/token", json={"username": username})
        return r.json()["access_token"]

    def call(self, method: str, path: str, *, user: str | None = None, json=None, headers=None, key=None,
             token=None, params=None, check: bool = True):
        """Запрос через Gateway. Для POST автоматически добавляется Idempotency-Key."""
        h = dict(headers or {})
        if token is None and user:
            token = self.token(user)
        if token:
            h["Authorization"] = f"Bearer {token}"
        if method == "POST" and key is not False and "Idempotency-Key" not in h:
            h["Idempotency-Key"] = key or str(uuid.uuid4())
        if self.contract and check and json is not None:
            self.contract.check_request_body(method, path, json)
        r = self.session.request(method, self.url["gateway"] + path, json=json, headers=h, params=params, timeout=15)
        if self.contract and check and not (path.startswith("/dev/") or r.status_code in (502, 504, 429)):
            body = r.json() if r.content and "json" in r.headers.get("Content-Type", "") else r.text
            if r.status_code == 401 and path.startswith("/api/") and not token:
                pass  # 401 от Gateway: проверяем по контракту так же
            self.contract.check_response(method, path.split("?")[0], r.status_code,
                                         r.headers.get("Content-Type", ""), body or None)
        return r

    def make_home(self, user: str, tz: str = "Europe/Berlin") -> str:
        r = self.call("POST", "/api/v1/homes", user=user, json={"name": "Квартира", "timezone": tz})
        assert r.status_code == 201, r.text
        home_id = r.json()["id"]
        for name in ("rules", "telemetry", "automation", "journal"):  # ждём, пока копии «дом -> владелец» дойдут
            wait_until(lambda n=name: self.svc(n).access.get(home_id), message=f"{name} не получил home-created")
        return home_id

    def add_device(self, user: str, home_id: str, dtype="air_conditioner", name="Кондиционер") -> str:
        r = self.call("POST", f"/api/v1/homes/{home_id}/devices", user=user, json={"type": dtype, "name": name})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def add_rule(self, user: str, home_id: str, device_id: str, action="turn_on", conditions=None, timer=None,
                 on_conflict=None):
        body = {"deviceId": device_id, "action": action, "conditions": conditions or {"temperature": ">25"}}
        if timer:
            body["timerMinutes"] = timer
        if on_conflict:
            body["onConflict"] = on_conflict
        return self.call("POST", f"/api/v1/homes/{home_id}/rules", user=user, json=body)

    def send_reading(self, user: str, home_id: str, source="simulation", **metrics):
        return self.call("POST", f"/api/v1/homes/{home_id}/readings", user=user, json={"source": source, **metrics})

    def device_state(self, user, home_id, device_id) -> str:
        return self.call("GET", f"/api/v1/homes/{home_id}/devices/{device_id}", user=user).json()["state"]

    def journal(self, user, home_id, etype=None) -> list:
        params = {"type": etype, "size": 100} if etype else {"size": 100}
        return self.call("GET", f"/api/v1/homes/{home_id}/journal", user=user, params=params).json()["items"]

    def set_fault(self, mode: str, delay: float = 0.0):
        r = requests.post(self.url["home"] + "/internal/v1/_faults", json={"mode": mode, "delaySeconds": delay})
        assert r.status_code == 200, r.text
