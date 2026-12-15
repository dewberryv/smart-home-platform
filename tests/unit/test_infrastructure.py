"""Модульные тесты общей инфраструктуры: идемпотентность, outbox, дедупликация, повторы, предохранитель, брокер."""
import importlib.util
import unittest
from unittest import mock

import requests

import tests.support.paths  # noqa: F401
from smarthome_common.clients import CircuitBreaker, DependencyError, ServiceClient
from smarthome_common.clock import FakeClock
from smarthome_common.db import Database
from smarthome_common.events import EventConsumer, Outbox
from smarthome_common.idempotency import Idempotency, run_idempotent
from smarthome_common.problem import ApiError
from tests.support.paths import ROOT


class IdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.idem = Idempotency(self.db, FakeClock())
        self.calls = 0

    def work(self, _):
        self.calls += 1
        return 201, {"n": self.calls}

    def test_work_runs_once_per_key(self):
        a = run_idempotent(self.idem, "k1", "s", {"x": 1}, self.work)
        b = run_idempotent(self.idem, "k1", "s", {"x": 1}, self.work)
        self.assertEqual((a, b), ((201, {"n": 1}, False), (201, {"n": 1}, True)))
        self.assertEqual(self.calls, 1)

    def test_same_key_other_body_is_conflict(self):
        run_idempotent(self.idem, "k1", "s", {"x": 1}, self.work)
        with self.assertRaises(ApiError) as ctx:
            run_idempotent(self.idem, "k1", "s", {"x": 2}, self.work)
        self.assertEqual(ctx.exception.status, 409)

    def test_failed_work_is_rolled_back_and_not_stored(self):
        self.db.execute("CREATE TABLE t (a)")

        def boom(_):
            self.db.execute("INSERT INTO t VALUES (1)")
            raise ApiError(409, "x", "x")
        with self.assertRaises(ApiError):
            run_idempotent(self.idem, "k2", "s", {}, boom)
        self.assertEqual(self.db.query("SELECT * FROM idempotency_keys"), [])
        self.assertEqual(self.db.query("SELECT * FROM t"), [])  # запись внутри транзакции откатилась

    def test_key_expires_after_24h(self):
        clock = FakeClock()
        idem = Idempotency(Database(), clock)
        run_idempotent(idem, "k", "s", {}, self.work)
        clock.advance(24 * 3600 + 1)
        self.assertFalse(run_idempotent(idem, "k", "s", {}, self.work)[2])


class FakeBroker:
    def __init__(self):
        self.fail, self.published = True, []

    def publish(self, routing_key, envelope):
        if self.fail:
            raise requests.ConnectionError("брокер недоступен")
        self.published.append(routing_key)


class OutboxTests(unittest.TestCase):
    def test_events_survive_broker_outage_and_keep_order(self):
        db, broker = Database(), FakeBroker()
        outbox = Outbox(db, broker)
        with db.transaction():
            outbox.add("a.first", {"eventId": "1"})
            outbox.add("a.second", {"eventId": "2"})
        self.assertEqual(outbox.flush(), 0)  # брокер недоступен: ничего не отправлено и ничего не потеряно
        self.assertEqual(outbox.pending(), 2)
        broker.fail = False
        self.assertEqual(outbox.flush(), 2)
        self.assertEqual(broker.published, ["a.first", "a.second"])
        self.assertEqual(outbox.pending(), 0)

    def test_event_is_not_stored_if_transaction_rolled_back(self):
        db = Database()
        outbox = Outbox(db, FakeBroker())
        with self.assertRaises(RuntimeError):
            with db.transaction():
                outbox.add("a.x", {})
                raise RuntimeError("сбой после записи события")
        self.assertEqual(outbox.pending(), 0)


class ConsumerTests(unittest.TestCase):
    ENVELOPE = {"eventId": "e1", "eventType": "x", "schemaVersion": 1, "occurredAt": "2026-01-01T00:00:00Z",
                "correlationId": "c", "payload": {}}

    def test_duplicate_event_is_processed_once(self):
        seen = []
        consumer = EventConsumer(Database(), lambda rk, env: seen.append(rk))
        self.assertEqual(consumer.handle("x.y", self.ENVELOPE), "processed")
        self.assertEqual(consumer.handle("x.y", self.ENVELOPE), "duplicate")
        self.assertEqual(seen, ["x.y"])

    def test_failed_handler_is_not_marked_processed(self):
        attempts = []

        def handler(rk, env):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("временный сбой")

        consumer = EventConsumer(Database(), handler)
        with self.assertRaises(RuntimeError):
            consumer.handle("x.y", self.ENVELOPE)
        self.assertEqual(consumer.handle("x.y", self.ENVELOPE), "processed")  # повторная доставка обработана

    def test_envelope_without_required_fields_is_rejected(self):
        consumer = EventConsumer(Database(), lambda *a: None)
        with self.assertRaises(ApiError):
            consumer.handle("x.y", {"eventId": "e2"})


class ServiceClientTests(unittest.TestCase):
    def make(self, **kw):
        self.sleeps = []
        return ServiceClient("http://x", retries=3, base_delay=0.5, sleep=self.sleeps.append, **kw)

    @staticmethod
    def response(status):
        r = requests.Response()
        r.status_code = status
        return r

    def test_retries_with_growing_pause_then_gives_up(self):
        client = self.make()
        with mock.patch("requests.request", side_effect=requests.Timeout()) as m:
            with self.assertRaises(DependencyError) as ctx:
                client.request("GET", "/p")
        self.assertEqual(m.call_count, 4)
        self.assertEqual(self.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual((ctx.exception.reason, ctx.exception.attempts), ("TIMEOUT", 4))

    def test_5xx_is_retried_and_can_recover(self):
        client = self.make()
        with mock.patch("requests.request", side_effect=[self.response(503), self.response(200)]) as m:
            self.assertEqual(client.request("GET", "/p").status_code, 200)
        self.assertEqual(m.call_count, 2)

    def test_4xx_is_returned_without_retry(self):
        client = self.make()
        with mock.patch("requests.request", return_value=self.response(404)) as m:
            self.assertEqual(client.request("GET", "/p").status_code, 404)
        self.assertEqual(m.call_count, 1)

    def test_circuit_breaker_opens_and_recovers(self):
        clock = FakeClock()
        breaker = CircuitBreaker(failure_threshold=2, reset_seconds=10, clock=clock)
        client = ServiceClient("http://x", retries=0, base_delay=0, breaker=breaker, sleep=lambda s: None)
        with mock.patch("requests.request", side_effect=requests.ConnectionError()) as m:
            for _ in range(2):
                with self.assertRaises(DependencyError):
                    client.request("GET", "/p")
            calls_before = m.call_count
            with self.assertRaises(DependencyError) as ctx:  # предохранитель открыт: до сети не доходим
                client.request("GET", "/p")
            self.assertEqual((m.call_count, ctx.exception.attempts), (calls_before, 0))
        clock.advance(11)  # прошло время: пропускаем пробный вызов, сервис ожил
        with mock.patch("requests.request", return_value=self.response(200)):
            self.assertEqual(client.request("GET", "/p").status_code, 200)
        self.assertFalse(breaker.is_open)


class BrokerTopicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("broker_app_unit", ROOT / "mocks" / "broker" / "app.py")
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_topic_patterns(self):
        m = self.mod.topic_matches
        self.assertTrue(m("telemetry.reading-recorded.*", "telemetry.reading-recorded.manual"))
        self.assertFalse(m("telemetry.reading-recorded.*", "telemetry.reading-recorded"))
        self.assertFalse(m("telemetry.reading-recorded.manual", "telemetry.reading-recorded.simulation"))
        self.assertTrue(m("home.#", "home.device-removed"))
        self.assertTrue(m("home.#", "home"))
        self.assertFalse(m("home.#", "rules.rule-created"))
        self.assertTrue(m("#", "a.b.c"))
        self.assertTrue(m("rules.rule-created", "rules.rule-created"))


if __name__ == "__main__":
    unittest.main()
