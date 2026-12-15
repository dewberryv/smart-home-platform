"""События: конверт, клиент брокера, outbox, приём событий (с защитой от дубликатов)."""
import json
import logging
import threading
import uuid

import requests
from flask import g, has_app_context, jsonify, request

from .clock import Clock, iso
from .problem import bad_request

log = logging.getLogger("events")

REQUIRED_FIELDS = ("eventId", "eventType", "schemaVersion", "occurredAt", "correlationId", "payload")


def make_event(event_type: str, payload: dict, *, clock: Clock | None = None, occurred_at=None,
               correlation_id: str | None = None) -> dict:
    """Единый конверт события (см. EventEnvelope в OpenAPI)."""
    if correlation_id is None:
        correlation_id = getattr(g, "correlation_id", None) if has_app_context() else None
    return {
        "eventId": str(uuid.uuid4()),
        "eventType": event_type,
        "schemaVersion": 1,
        "occurredAt": iso(occurred_at or (clock or Clock()).now()),
        "correlationId": correlation_id or str(uuid.uuid4()),
        "payload": payload,
    }


class BrokerClient:
    """Клиент брокера сообщений (в этой работе: мок-брокер из mocks/broker)."""

    def __init__(self, base_url: str, timeout: float = 2.0):
        self.base_url, self.timeout = base_url.rstrip("/"), timeout

    def publish(self, routing_key: str, envelope: dict):
        r = requests.post(f"{self.base_url}/v1/publish", json={"routingKey": routing_key, "message": envelope},
                          timeout=self.timeout)
        r.raise_for_status()

    def subscribe(self, queue: str, url: str, bindings: list[str]):
        r = requests.put(f"{self.base_url}/v1/queues/{queue}", json={"url": url, "bindings": bindings},
                         timeout=self.timeout)
        r.raise_for_status()


def subscribe_in_background(broker: BrokerClient, queue: str, url: str, bindings: list[str],
                            stop: threading.Event, retry_seconds: float = 1.0):
    """Регистрирует подписку; пока брокер не доступен, повторяет попытки."""

    def run():
        while not stop.is_set():
            try:
                broker.subscribe(queue, url, bindings)
                log.info("подписка %s оформлена: %s", queue, bindings)
                return
            except requests.RequestException as exc:
                log.warning("брокер недоступен (%s), повтор через %.1f с", exc.__class__.__name__, retry_seconds)
                stop.wait(retry_seconds)

    t = threading.Thread(target=run, name=f"subscribe-{queue}", daemon=True)
    t.start()
    return t


class Outbox:
    """Transactional outbox.

    Событие записывается в таблицу в ТОЙ ЖЕ транзакции, что и изменение данных. Отдельный поток
    затем отправляет его в брокер и повторяет попытки, пока брокер не примет. Порядок сохраняется:
    при первой неудаче отправка останавливается.
    """

    def __init__(self, db, broker: BrokerClient, interval: float = 1.0):
        self.db, self.broker, self.interval = db, broker, interval
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread = None
        db.executescript(
            """CREATE TABLE IF NOT EXISTS outbox (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, routing_key TEXT NOT NULL,
                   envelope TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);"""
        )

    def add(self, routing_key: str, envelope: dict):
        """Вызывать внутри транзакции изменения данных."""
        self.db.execute("INSERT INTO outbox (routing_key, envelope) VALUES (?,?)",
                        (routing_key, json.dumps(envelope, ensure_ascii=False)))
        self._wake.set()

    def pending(self) -> int:
        return self.db.one("SELECT COUNT(*) AS n FROM outbox")["n"]

    def flush(self) -> int:
        """Отправляет накопленные события по порядку. Возвращает число отправленных."""
        sent = 0
        for row in self.db.query("SELECT * FROM outbox ORDER BY id LIMIT 100"):
            try:
                self.broker.publish(row["routing_key"], json.loads(row["envelope"]))
            except requests.RequestException as exc:
                self.db.execute("UPDATE outbox SET attempts=attempts+1 WHERE id=?", (row["id"],))
                log.warning("outbox: не удалось отправить %s (%s), повторим", row["routing_key"],
                            exc.__class__.__name__)
                break
            self.db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
            sent += 1
        return sent

    def start(self):
        def loop():
            while not self._stop.is_set():
                self._wake.wait(self.interval)
                self._wake.clear()
                if self._stop.is_set():
                    break
                try:
                    self.flush()
                except Exception:  # поток не должен умирать
                    log.exception("outbox: ошибка отправки")

        self._thread = threading.Thread(target=loop, name="outbox-relay", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()


class EventConsumer:
    """Приём событий от брокера. Дубликаты (тот же eventId) отбрасываются.

    transactional=True: обработчик и отметка «обработано» выполняются в одной транзакции
    (для обработчиков, которые только пишут в свою БД).
    transactional=False: обработчик сам управляет транзакциями и может ходить в сеть;
    отметка ставится после успешной обработки, а сам обработчик обязан быть идемпотентным.
    """

    def __init__(self, db, handler, *, transactional: bool = True):
        self.db, self.handler, self.transactional = db, handler, transactional
        db.executescript(
            """CREATE TABLE IF NOT EXISTS processed_events (
                   event_id TEXT PRIMARY KEY, routing_key TEXT NOT NULL);"""
        )

    def _seen(self, event_id: str) -> bool:
        return self.db.one("SELECT 1 AS x FROM processed_events WHERE event_id=?", (event_id,)) is not None

    def handle(self, routing_key: str, envelope: dict) -> str:
        missing = [f for f in REQUIRED_FIELDS if f not in envelope]
        if missing:
            raise bad_request(f"В событии нет обязательных полей: {', '.join(missing)}")
        event_id = envelope["eventId"]
        if self._seen(event_id):
            log.info("дубликат события %s (%s) отброшен", event_id, routing_key)
            return "duplicate"
        if self.transactional:
            with self.db.transaction():
                self.handler(routing_key, envelope)
                self.db.execute("INSERT INTO processed_events VALUES (?,?)", (event_id, routing_key))
        else:
            self.handler(routing_key, envelope)
            self.db.execute("INSERT OR IGNORE INTO processed_events VALUES (?,?)", (event_id, routing_key))
        return "processed"

    def register(self, app):
        """Точка, на которую мок-брокер доставляет сообщения (вместо подписки на очередь RabbitMQ)."""

        @app.post("/internal/v1/events")
        def receive_event():
            envelope = request.get_json(silent=True)
            if not isinstance(envelope, dict):
                raise bad_request("Ожидается JSON-конверт события")
            routing_key = request.headers.get("X-Routing-Key") or envelope.get("eventType", "")
            g.correlation_id = envelope.get("correlationId", getattr(g, "correlation_id", None))
            return jsonify({"status": self.handle(routing_key, envelope)})
