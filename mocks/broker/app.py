"""Мок брокера сообщений (замена RabbitMQ для локального запуска и тестов).

Повторяет поведение, важное для проекта:
  * один topic exchange: сообщение уходит в каждую очередь, чей шаблон подходит к routing key
    (``*`` = ровно одно слово, ``#`` = ноль или больше слов, слова разделены точками);
  * у каждого подписчика своя очередь; порядок внутри очереди сохраняется;
  * доставка at-least-once: сообщение остаётся в очереди, пока подписчик не ответит 2xx;
  * подписчик недоступен (обрыв связи) = сообщение ждёт; подписчик отвечает ошибкой = повторы
    с нарастающей паузой, после MAX_ATTEMPTS сообщение уходит в dead letter queue (DLQ).
Отличие от RabbitMQ: доставка идёт HTTP-вызовом POST <url>/internal/v1/events, а не через протокол AMQP.
"""
import os
import sys
import threading
from collections import deque
from pathlib import Path

_here = Path(__file__).resolve()
for _c in (_here.parents[1] / "common", _here.parents[2] / "services" / "common"):
    if (_c / "smarthome_common").is_dir():
        sys.path.insert(0, str(_c))
        break

import logging  # noqa: E402

import requests  # noqa: E402
from flask import jsonify, request  # noqa: E402

from smarthome_common.app_factory import make_app  # noqa: E402
from smarthome_common.problem import bad_request, not_found  # noqa: E402

log = logging.getLogger("broker")


def topic_matches(pattern: str, routing_key: str) -> bool:
    """Сопоставление routing key с шаблоном topic exchange."""
    p, k = pattern.split("."), routing_key.split(".")

    def match(i: int, j: int) -> bool:
        if i == len(p):
            return j == len(k)
        if p[i] == "#":
            return any(match(i + 1, jj) for jj in range(j, len(k) + 1))
        if j == len(k):
            return False
        return (p[i] == "*" or p[i] == k[j]) and match(i + 1, j + 1)

    return match(0, 0)


class Queue:
    def __init__(self, name: str, url: str, bindings: list[str]):
        self.name, self.url, self.bindings = name, url.rstrip("/"), list(bindings)
        self.items: deque = deque()
        self.cond = threading.Condition()
        self.delivered = 0
        self.dlq: list[dict] = []


class Broker:
    def __init__(self, max_attempts: int = 5, base_delay: float = 0.2, offline_delay: float = 0.5,
                 timeout: float = 3.0):
        self.max_attempts, self.base_delay, self.offline_delay, self.timeout = \
            max_attempts, base_delay, offline_delay, timeout
        self.queues: dict[str, Queue] = {}
        self.lock = threading.Lock()
        self._stop = threading.Event()

    def declare(self, name: str, url: str, bindings: list[str]) -> Queue:
        with self.lock:
            q = self.queues.get(name)
            if q:  # повторное объявление: обновляем адрес и привязки, сообщения не теряем
                q.url, q.bindings = url.rstrip("/"), list(bindings)
                return q
            q = self.queues[name] = Queue(name, url, bindings)
            threading.Thread(target=self._worker, args=(q,), name=f"queue-{name}", daemon=True).start()
            return q

    def publish(self, routing_key: str, message: dict) -> int:
        routed = 0
        with self.lock:
            targets = [q for q in self.queues.values() if any(topic_matches(b, routing_key) for b in q.bindings)]
        for q in targets:
            with q.cond:
                q.items.append({"routingKey": routing_key, "message": message, "attempts": 0})
                q.cond.notify()
            routed += 1
        log.info("publish %s -> %d очередей", routing_key, routed)
        return routed

    def _worker(self, q: Queue):
        while not self._stop.is_set():
            with q.cond:
                while not q.items and not self._stop.is_set():
                    q.cond.wait(0.5)
                if self._stop.is_set():
                    return
                item = q.items[0]  # пока не подтверждено, сообщение остаётся в голове очереди
            outcome = self._deliver(q, item)
            if outcome == "offline":
                self._stop.wait(self.offline_delay)
                continue
            with q.cond:
                if outcome == "ok":
                    q.items.popleft()
                    q.delivered += 1
                elif item["attempts"] >= self.max_attempts:
                    q.items.popleft()
                    q.dlq.append({"routingKey": item["routingKey"], "message": item["message"],
                                  "attempts": item["attempts"]})
                    log.error("сообщение %s ушло в DLQ очереди %s", item["routingKey"], q.name)
            if outcome == "error":
                self._stop.wait(self.base_delay * (2 ** (item["attempts"] - 1)))

    def _deliver(self, q: Queue, item: dict) -> str:
        try:
            r = requests.post(q.url + "/internal/v1/events", json=item["message"], timeout=self.timeout,
                              headers={"X-Routing-Key": item["routingKey"],
                                       "X-Correlation-Id": item["message"].get("correlationId", "")})
        except (requests.ConnectionError, requests.Timeout):
            return "offline"
        if 200 <= r.status_code < 300:
            return "ok"
        item["attempts"] += 1
        log.warning("очередь %s: %s вернул %s (попытка %d/%d)", q.name, q.url, r.status_code,
                    item["attempts"], self.max_attempts)
        return "error"

    def stop(self):
        self._stop.set()

    def stats(self) -> list[dict]:
        with self.lock:
            return [{"queue": q.name, "url": q.url, "bindings": q.bindings, "waiting": len(q.items),
                     "delivered": q.delivered, "deadLettered": len(q.dlq)} for q in self.queues.values()]


def create_app(broker: Broker | None = None):
    app = make_app("mock-broker")
    broker = broker or Broker(
        max_attempts=int(os.environ.get("MAX_ATTEMPTS", 5)),
        base_delay=float(os.environ.get("RETRY_BASE_DELAY", 0.2)))
    app.extensions["broker"] = broker

    @app.put("/v1/queues/<name>")
    def declare_queue(name):
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get("url"), str) or not isinstance(body.get("bindings"), list) or not body["bindings"]:
            raise bad_request("Нужны поля url (строка) и bindings (непустой список шаблонов)")
        broker.declare(name, body["url"], body["bindings"])
        return jsonify({"queue": name, "bindings": body["bindings"]})

    @app.get("/v1/queues")
    def list_queues():
        return jsonify(broker.stats())

    @app.post("/v1/publish")
    def publish():
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get("routingKey"), str) or not isinstance(body.get("message"), dict):
            raise bad_request("Нужны поля routingKey (строка) и message (объект)")
        return jsonify({"routedTo": broker.publish(body["routingKey"], body["message"])}), 202

    @app.get("/v1/queues/<name>/dlq")
    def dead_letters(name):
        q = broker.queues.get(name)
        if not q:
            raise not_found("Очередь не найдена")
        return jsonify(q.dlq)

    return app


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8090))
    create_app().run(host="0.0.0.0", port=port, threaded=True)
