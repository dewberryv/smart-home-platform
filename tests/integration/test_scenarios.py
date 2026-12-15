"""Интеграционные тесты: вся система (Gateway + 5 сервисов + мок-брокер) с настоящим HTTP между компонентами.

Каждый ответ Gateway автоматически сверяется с OpenAPI-контрактом из api/*.yaml (см. tests/support/contract.py).
"""
import json
import unittest
import uuid

import requests

from tests.support.harness import System, wait_until


def event(event_type, payload, event_id=None, occurred_at="2026-11-15T14:00:00.000Z"):
    return {"eventId": event_id or str(uuid.uuid4()), "eventType": event_type, "schemaVersion": 1,
            "occurredAt": occurred_at, "correlationId": str(uuid.uuid4()), "payload": payload}


class SystemTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = System()
        cls.s.start()

    @classmethod
    def tearDownClass(cls):
        cls.s.stop()

    def setUp(self):
        self.user = "user-" + uuid.uuid4().hex[:8]
        self.home = self.s.make_home(self.user)
        self.engine = self.s.svc("automation").engine

    # ---- помощники ожидания
    def wait_rules_loaded(self, count=1):
        wait_until(lambda: len(self.s.svc("automation").db.query(
            "SELECT 1 FROM rules_copy WHERE home_id=?", (self.home,))) == count, message="automation не получил правило")

    def active_action(self, device):
        items = self.s.call("GET", f"/api/v1/homes/{self.home}/active-actions", user=self.user).json()["items"]
        return next((a for a in items if a["deviceId"] == device), None)

    def timers(self):
        return self.s.call("GET", f"/api/v1/homes/{self.home}/timers", user=self.user).json()["items"]

    def setup_rule(self, timer=30):
        device = self.s.add_device(self.user, self.home)
        self.assertEqual(self.s.add_rule(self.user, self.home, device, timer=timer).status_code, 201)
        self.wait_rules_loaded()
        return device


class HappyPathTests(SystemTestCase):
    def test_reading_turns_device_on_then_timer_turns_it_off(self):
        """Сквозной сценарий (сага): telemetry -> automation -> home -> journal и обратная команда по таймеру."""
        device = self.setup_rule(timer=30)
        r = self.s.send_reading(self.user, self.home, temperature=26.4, humidity=48.5, light=62, motion=False)
        self.assertEqual(r.status_code, 201)

        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "on", message="устройство не включилось")
        self.engine.wait_idle()
        wait_until(lambda: (self.active_action(device) or {}).get("status") == "APPLIED")
        timers = self.timers()
        self.assertEqual(len(timers), 1)
        self.assertEqual(timers[0]["status"], "ACTIVE")
        self.assertTrue(1700 <= timers[0]["remainingSeconds"] <= 1800)

        wait_until(lambda: {"RULE_FIRED", "TIMER_STARTED", "DEVICE_STATE_CHANGED", "RULE_CREATED"}
                   <= {e["type"] for e in self.s.journal(self.user, self.home)}, message="журнал не получил события")
        entries = {e["type"]: e for e in self.s.journal(self.user, self.home)}
        # события одного сценария связаны общим correlationId
        self.assertEqual(entries["RULE_FIRED"]["correlationId"], entries["DEVICE_STATE_CHANGED"]["correlationId"])
        self.assertEqual(entries["RULE_FIRED"]["correlationId"], entries["TIMER_STARTED"]["correlationId"])

        # синхронные «холодные» загрузки копий (automation -> rules, automation -> telemetry)
        state = self.s.svc("automation").db.one("SELECT * FROM home_state WHERE home_id=?", (self.home,))
        self.assertEqual((state["rules_loaded"], state["snapshot_loaded"]), (1, 1))

        # проходит 31 минута: таймер истекает, устройство возвращается в исходное состояние
        self.s.clock.advance(31 * 60)
        self.engine.tick()
        self.engine.wait_idle()
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "off", message="устройство не выключилось")
        self.assertEqual(self.timers(), [])
        wait_until(lambda: "TIMER_EXPIRED" in {e["type"] for e in self.s.journal(self.user, self.home)})
        self.assertEqual(self.active_action(device)["action"], "turn_off")

    def test_timer_is_extended_while_condition_holds(self):
        device = self.setup_rule(timer=30)
        self.s.send_reading(self.user, self.home, temperature=26)
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "on")
        self.engine.wait_idle()
        self.s.clock.advance(600)
        self.s.send_reading(self.user, self.home, temperature=27)
        wait_until(lambda: "TIMER_EXTENDED" in {e["type"] for e in self.s.journal(self.user, self.home)},
                   message="таймер не продлён")
        self.assertTrue(1700 <= self.timers()[0]["remainingSeconds"] <= 1800)  # снова почти 30 минут
        self.assertEqual(len(self.s.journal(self.user, self.home, "RULE_FIRED")), 1)  # команда не повторялась

    def test_periodic_check_ignores_stale_snapshot(self):
        """Датчики замолчали: плановая проверка не должна бесконечно продлевать таймер по старому показанию."""
        device = self.setup_rule(timer=30)
        self.s.send_reading(self.user, self.home, temperature=26)
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "on")
        self.engine.wait_idle()
        before = self.timers()[0]["endsAt"]
        self.s.clock.advance(300)  # показаний нет 5 минут (порог свежести 120 с)
        self.engine.evaluate_all()
        self.engine.wait_idle()
        self.assertEqual(self.timers()[0]["endsAt"], before)  # таймер не продлён
        self.s.send_reading(self.user, self.home, temperature=26)  # датчики снова заговорили
        wait_until(lambda: self.timers()[0]["endsAt"] != before, message="свежее показание должно продлить таймер")

    def test_rule_does_not_fire_when_condition_is_false(self):
        device = self.setup_rule()
        self.s.send_reading(self.user, self.home, temperature=20)
        self.engine.wait_idle()
        self.assertEqual(self.s.device_state(self.user, self.home, device), "off")
        self.assertIsNone(self.active_action(device))

    def test_manual_reading_is_journaled_but_automatic_is_not(self):
        self.setup_rule()
        self.s.send_reading(self.user, self.home, source="manual", temperature=21.5, motion=True)
        self.s.send_reading(self.user, self.home, source="simulation", temperature=22)
        wait_until(lambda: self.s.journal(self.user, self.home, "MANUAL_READING"), message="нет записи о ручном вводе")
        self.engine.wait_idle()
        self.assertEqual(len(self.s.journal(self.user, self.home, "MANUAL_READING")), 1)
        self.assertIn("температура 21.5°C", self.s.journal(self.user, self.home, "MANUAL_READING")[0]["message"])


class FailureAndCompensationTests(SystemTestCase):
    def test_home_service_unavailable_triggers_compensation_then_recovers(self):
        """Сбой на шаге «команда устройству»: таймер отменяется, действие FAILED, событие, журнал; потом успех."""
        device = self.setup_rule(timer=30)
        self.s.set_fault("unavailable")
        try:
            self.s.send_reading(self.user, self.home, temperature=26)
            wait_until(lambda: (self.active_action(device) or {}).get("status") == "FAILED", message="нет компенсации")
        finally:
            self.s.set_fault("none")
        self.assertEqual(self.timers(), [])  # таймер отменён
        self.assertEqual(self.s.device_state(self.user, self.home, device), "off")  # устройство не тронуто
        wait_until(lambda: self.s.journal(self.user, self.home, "COMMAND_FAILED"), message="журнал не получил сбой")
        failed = self.s.journal(self.user, self.home, "COMMAND_FAILED")[0]
        self.assertEqual((failed["details"]["reason"], failed["details"]["attempts"]), ("SERVICE_UNAVAILABLE", 4))
        self.assertIn("cancelledTimerId", failed["details"])
        self.assertEqual(self.s.journal(self.user, self.home, "RULE_FIRED"), [])

        # сервис ожил: следующее показание повторяет попытку и сценарий завершается успешно
        self.s.send_reading(self.user, self.home, temperature=27)
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "on", message="повтор не сработал")
        self.engine.wait_idle()
        wait_until(lambda: (self.active_action(device) or {}).get("status") == "APPLIED")
        self.assertEqual(len(self.timers()), 1)

    def test_lost_response_is_safe_thanks_to_idempotency_key(self):
        """Команда выполнена, но ответ потерян: повтор с тем же ключом не меняет состояние второй раз."""
        device = self.setup_rule(timer=None)
        self.s.set_fault("apply_then_fail_once")
        self.s.send_reading(self.user, self.home, temperature=26)
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "on")
        self.engine.wait_idle()
        wait_until(lambda: (self.active_action(device) or {}).get("status") == "APPLIED", message="повтор не подтвердил")
        wait_until(lambda: self.s.journal(self.user, self.home, "DEVICE_STATE_CHANGED"))
        self.engine.wait_idle()
        self.assertEqual(len(self.s.journal(self.user, self.home, "DEVICE_STATE_CHANGED")), 1)  # без дубля
        self.assertEqual(self.s.journal(self.user, self.home, "COMMAND_FAILED"), [])

    def test_timeout_is_reported_with_reason_timeout(self):
        device = self.setup_rule(timer=30)
        old_timeout, self.engine.home.timeout = self.engine.home.timeout, 0.2
        self.s.set_fault("slow", delay=0.6)
        try:
            self.s.send_reading(self.user, self.home, temperature=26)
            wait_until(lambda: (self.active_action(device) or {}).get("status") == "FAILED", timeout=10)
            wait_until(lambda: self.s.journal(self.user, self.home, "COMMAND_FAILED"))
        finally:
            self.s.set_fault("none")
            self.engine.home.timeout = old_timeout
        self.assertEqual(self.s.journal(self.user, self.home, "COMMAND_FAILED")[0]["details"]["reason"], "TIMEOUT")
        wait_until(lambda: True, timeout=0.1)

    def test_pending_action_is_recovered_after_crash(self):
        """automation «упал» после фиксации PENDING, не успев отправить команду: фоновая задача её довыполняет."""
        device = self.s.add_device(self.user, self.home)
        now = self.s.clock.now()
        from smarthome_common.clock import iso
        self.s.svc("automation").db.execute(
            "INSERT INTO active_actions VALUES (?,?,?,?,?,?,?,?)",
            (device, self.home, "turn_on", str(uuid.uuid4()), "PENDING", str(uuid.uuid4()), str(uuid.uuid4()), iso(now)))
        self.engine.tick()  # PENDING ещё «свежий»: не трогаем
        self.engine.wait_idle()
        self.assertEqual(self.s.device_state(self.user, self.home, device), "off")
        self.s.clock.advance(11)
        self.engine.tick()
        self.engine.wait_idle()
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "on", message="не восстановлено")
        self.assertEqual(self.active_action(device)["status"], "APPLIED")

    def test_failed_reverse_command_keeps_timer_and_retries(self):
        device = self.setup_rule(timer=30)
        self.s.send_reading(self.user, self.home, temperature=26)
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "on")
        self.engine.wait_idle()
        self.s.clock.advance(31 * 60)
        self.s.set_fault("unavailable")
        try:
            self.engine.tick()
            self.engine.wait_idle()
            self.assertEqual(self.timers()[0]["status"], "EXPIRED_PENDING")  # таймер не потерян
            self.assertEqual(self.s.device_state(self.user, self.home, device), "on")
        finally:
            self.s.set_fault("none")
        self.s.clock.advance(301)  # пауза между попытками прошла (в стенде до 300 с)
        self.engine.tick()
        self.engine.wait_idle()
        wait_until(lambda: self.s.device_state(self.user, self.home, device) == "off", message="обратная команда не прошла")
        self.assertEqual(self.timers(), [])


class RulesTests(SystemTestCase):
    def test_conflict_duplicate_and_replace(self):
        device = self.s.add_device(self.user, self.home)
        a = self.s.add_rule(self.user, self.home, device, "turn_on", {"temperature": ">25"}).json()["rule"]
        dup = self.s.add_rule(self.user, self.home, device, "turn_on", {"temperature": ">25"})
        self.assertEqual((dup.status_code, dup.json()["type"].rsplit("/", 1)[1]), (409, "duplicate-rule"))
        clash = self.s.add_rule(self.user, self.home, device, "turn_off", {"temperature": ">27"})
        self.assertEqual(clash.status_code, 409)
        self.assertTrue(clash.json()["type"].endswith("rule-conflict"))
        self.assertEqual(clash.json()["conflictingRuleIds"], [a["id"]])

        ok = self.s.add_rule(self.user, self.home, device, "turn_off", {"temperature": ">27"}, on_conflict="replace")
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.json()["replacedRuleIds"], [a["id"]])
        rules = self.s.call("GET", f"/api/v1/homes/{self.home}/rules", user=self.user).json()
        self.assertEqual([r["id"] for r in rules["items"]], [ok.json()["rule"]["id"]])
        # события дошли: automation обновил копию правил, журнал записал замену
        wait_until(lambda: [r["rule_id"] for r in self.s.svc("automation").db.query(
            "SELECT rule_id FROM rules_copy WHERE home_id=?", (self.home,))] == [ok.json()["rule"]["id"]])
        wait_until(lambda: self.s.journal(self.user, self.home, "RULE_DELETED"))
        self.assertIn("заменено", self.s.journal(self.user, self.home, "RULE_DELETED")[0]["message"])

    def test_list_and_resolve_conflicts(self):
        """Конфликтующие правила через API не создать (их блокирует проверка), поэтому вставляем «импортированные»."""
        device = self.s.add_device(self.user, self.home)
        db, ids = self.s.svc("rules").db, [str(uuid.uuid4()), str(uuid.uuid4())]
        for rid, action, temp in ((ids[0], "turn_on", ">25"), (ids[1], "turn_off", ">27")):
            db.execute("INSERT INTO rules VALUES (?,?,?,?,?,?,?)", (rid, self.home, device, action,
                                                                    json.dumps({"temperature": temp}), None, "2026-11-15T10:00:00.000Z"))
        found = self.s.call("GET", f"/api/v1/homes/{self.home}/rules/conflicts", user=self.user).json()
        self.assertEqual(found["totalItems"], 1)
        self.assertEqual(found["items"][0]["conditions"], ["температура"])

        body = {"resolutions": [{"ruleAId": ids[0], "ruleBId": ids[1], "keepA": True, "keepB": False}]}
        r = self.s.call("POST", f"/api/v1/homes/{self.home}/rules/conflicts/resolutions", user=self.user, json=body)
        self.assertEqual((r.status_code, r.json()["removedRuleIds"]), (200, [ids[1]]))
        self.assertEqual(self.s.call("GET", f"/api/v1/homes/{self.home}/rules/conflicts", user=self.user).json()["totalItems"], 0)
        again = self.s.call("POST", f"/api/v1/homes/{self.home}/rules/conflicts/resolutions", user=self.user, json=body)
        self.assertEqual(again.status_code, 404)  # правило B уже удалено

    def test_validation_errors_use_problem_details(self):
        device = self.s.add_device(self.user, self.home)
        r = self.s.call("POST", f"/api/v1/homes/{self.home}/rules", user=self.user, check=False,
                        json={"deviceId": device, "action": "turn_on",
                              "conditions": {"temperature": "очень жарко", "color": 1}})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.headers["Content-Type"], "application/problem+json")
        fields = {e["field"] for e in r.json()["errors"]}
        self.assertEqual(fields, {"conditions.temperature", "conditions.color"})

    def test_rule_for_unknown_device_is_404(self):
        r = self.s.add_rule(self.user, self.home, str(uuid.uuid4()))
        self.assertEqual(r.status_code, 404)

    def test_rule_creation_fails_with_503_when_home_service_is_down(self):
        """Синхронный вызов rules -> home недоступен: ошибка в едином формате, правило не создаётся."""
        import importlib.util
        from tests.support.paths import ROOT
        spec = importlib.util.spec_from_file_location("rules_dead_home", ROOT / "services" / "rules-service" / "app.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        app = mod.create_app({"home_url": "http://127.0.0.1:9", "retry_base_delay": 0.01})  # на порту 9 никого нет
        app.extensions["svc"].access.add(self.home, self.user, "Europe/Berlin")
        r = app.test_client().post(f"/api/v1/homes/{self.home}/rules", headers={
            "X-User-Id": self.user, "Idempotency-Key": str(uuid.uuid4())},
            json={"deviceId": str(uuid.uuid4()), "action": "turn_on", "conditions": {"temperature": ">25"}})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.headers["Content-Type"], "application/problem+json")
        self.assertEqual(app.extensions["svc"].db.query("SELECT * FROM rules"), [])
        self.s.contract.check_response("POST", f"/api/v1/homes/{self.home}/rules", 503, r.headers["Content-Type"], r.get_json())

    def test_idempotency_key_on_rule_creation(self):
        device = self.s.add_device(self.user, self.home)
        body = {"deviceId": device, "action": "turn_on", "conditions": {"temperature": ">25"}}
        path, key = f"/api/v1/homes/{self.home}/rules", str(uuid.uuid4())
        r1 = self.s.call("POST", path, user=self.user, json=body, key=key)
        r2 = self.s.call("POST", path, user=self.user, json=body, key=key)
        self.assertEqual((r1.status_code, r2.status_code), (201, 201))
        self.assertEqual(r1.json(), r2.json())
        self.assertEqual(r2.headers.get("Idempotent-Replay"), "true")
        self.assertEqual(self.s.call("GET", path, user=self.user).json()["totalItems"], 1)
        other = self.s.call("POST", path, user=self.user, json={**body, "action": "turn_off"}, key=key)
        self.assertEqual((other.status_code, other.json()["type"].rsplit("/", 1)[1]), (409, "idempotency-key-reuse"))
        missing = self.s.call("POST", path, user=self.user, json=body, key=False)
        self.assertEqual(missing.status_code, 400)

    def test_removing_device_removes_its_rules_everywhere(self):
        device = self.setup_rule()
        self.assertEqual(self.s.call("DELETE", f"/api/v1/homes/{self.home}/devices/{device}", user=self.user).status_code, 204)
        wait_until(lambda: self.s.call("GET", f"/api/v1/homes/{self.home}/rules", user=self.user).json()["totalItems"] == 0,
                   message="правила устройства не удалены")
        self.wait_rules_loaded(0)
        wait_until(lambda: self.s.journal(self.user, self.home, "RULE_DELETED"))
        self.assertEqual(self.s.journal(self.user, self.home, "RULE_DELETED")[0]["details"]["reason"], "device_removed")


class MessagingTests(SystemTestCase):
    def deliver(self, service, routing_key, envelope):
        r = requests.post(self.s.url[service] + "/internal/v1/events", json=envelope, headers={"X-Routing-Key": routing_key})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["status"]

    def test_duplicate_event_is_ignored(self):
        rule = {"id": str(uuid.uuid4()), "homeId": self.home, "deviceId": str(uuid.uuid4()), "action": "turn_on",
                "conditions": {"temperature": ">25"}, "createdAt": "2026-11-15T10:00:00.000Z"}
        env = event("rules.rule-created", {"rule": rule})
        self.assertEqual(self.deliver("automation", "rules.rule-created", env), "processed")
        self.assertEqual(self.deliver("automation", "rules.rule-created", env), "duplicate")
        self.wait_rules_loaded(1)

    def test_stale_reading_does_not_overwrite_newer_snapshot(self):
        new = event("telemetry.reading-recorded", {"readingId": str(uuid.uuid4()), "homeId": self.home,
                                                   "source": "simulation", "temperature": 20.0},
                    occurred_at="2026-11-15T14:00:10.000Z")
        old = event("telemetry.reading-recorded", {"readingId": str(uuid.uuid4()), "homeId": self.home,
                                                   "source": "simulation", "temperature": 30.0},
                    occurred_at="2026-11-15T14:00:05.000Z")
        self.deliver("automation", "telemetry.reading-recorded.simulation", new)
        self.deliver("automation", "telemetry.reading-recorded.simulation", old)
        row = self.s.svc("automation").db.one("SELECT temperature FROM home_state WHERE home_id=?", (self.home,))
        self.assertEqual(row["temperature"], 20.0)

    def test_broker_routes_only_matching_events_and_retries_failed_delivery(self):
        stats = {q["queue"]: q for q in self.s.broker.stats()}
        self.assertIn("telemetry.reading-recorded.*", stats["automation.events"]["bindings"])
        self.assertEqual(stats["journal.events"]["deadLettered"], 0)
        # событие без обязательных полей сервис отвергает (400): брокер повторяет доставку и отправляет в DLQ
        bad = {"eventId": str(uuid.uuid4())}
        requests.post(self.s.url["broker"] + "/v1/publish", json={"routingKey": "rules.rule-deleted", "message": bad})
        wait_until(lambda: {q["queue"]: q for q in self.s.broker.stats()}["automation.events"]["deadLettered"] == 1,
                   timeout=8, message="сообщение не попало в DLQ")
        dlq = requests.get(self.s.url["broker"] + "/v1/queues/automation.events/dlq").json()
        self.assertEqual(dlq[0]["routingKey"], "rules.rule-deleted")
        # «ядовитое» сообщение не заблокировало очередь: следующее нормальное событие обработано
        rule = {"id": str(uuid.uuid4()), "homeId": self.home, "deviceId": str(uuid.uuid4()), "action": "turn_on",
                "conditions": {}, "createdAt": "2026-11-15T10:00:00.000Z"}
        requests.post(self.s.url["broker"] + "/v1/publish",
                      json={"routingKey": "rules.rule-created", "message": event("rules.rule-created", {"rule": rule})})
        self.wait_rules_loaded(1)


class TelemetryAndJournalTests(SystemTestCase):
    def test_snapshot_merges_metrics_and_ignores_late_reading(self):
        base = f"/api/v1/homes/{self.home}"
        self.s.call("POST", base + "/readings", user=self.user,
                    json={"source": "sensor", "occurredAt": "2026-11-15T14:00:10Z", "temperature": 24.0})
        self.s.call("POST", base + "/readings", user=self.user,
                    json={"source": "sensor", "occurredAt": "2026-11-15T14:00:20Z", "humidity": 55, "motion": True})
        self.s.call("POST", base + "/readings", user=self.user,
                    json={"source": "sensor", "occurredAt": "2026-11-15T14:00:05Z", "temperature": 79.0})  # запоздало
        latest = self.s.call("GET", base + "/readings/latest", user=self.user).json()
        self.assertEqual((latest["temperature"], latest["humidity"], latest["motion"]), (24.0, 55, True))
        history = self.s.call("GET", base + "/readings", user=self.user,
                              params={"from": "2026-11-15T14:00:08Z", "to": "2026-11-15T14:00:30Z"}).json()
        self.assertEqual(history["totalItems"], 2)
        self.assertEqual(history["items"][0]["occurredAt"], "2026-11-15T14:00:20.000Z")  # новые сначала

    def test_reading_validation(self):
        base = f"/api/v1/homes/{self.home}/readings"
        bad = self.s.call("POST", base, user=self.user, json={"source": "sensor", "temperature": 500}, check=False)
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.json()["errors"][0]["field"], "temperature")
        empty = self.s.call("POST", base, user=self.user, json={"source": "sensor"}, check=False)
        self.assertEqual(empty.status_code, 422)
        wrong_source = self.s.call("POST", base, user=self.user, json={"source": "magic", "temperature": 1}, check=False)
        self.assertEqual(wrong_source.status_code, 422)
        self.assertEqual(self.s.call("GET", base + "/latest", user=self.user).status_code, 404)

    def test_journal_paging_export_and_clear(self):
        device = self.s.add_device(self.user, self.home)
        for t in (20, 21, 22):
            self.s.add_rule(self.user, self.home, device, "turn_on", {"temperature": f">{t}"})
        wait_until(lambda: len(self.s.journal(self.user, self.home, "RULE_CREATED")) == 3)
        path = f"/api/v1/homes/{self.home}/journal"
        page = self.s.call("GET", path, user=self.user, params={"page": 1, "size": 2}).json()
        self.assertEqual((len(page["items"]), page["totalItems"]), (2, 3))
        self.assertEqual(self.s.call("GET", path, user=self.user, params={"size": 0}).status_code, 400)
        export = self.s.call("GET", path + "/export", user=self.user)
        self.assertTrue(export.headers["Content-Type"].startswith("text/plain"))
        self.assertIn("attachment", export.headers["Content-Disposition"])
        lines = export.text.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[0], r"^\[\d\d:\d\d:\d\d\] Добавлено правило")
        self.assertEqual(self.s.call("DELETE", path, user=self.user).status_code, 204)
        after = self.s.call("GET", path, user=self.user).json()
        self.assertEqual([e["type"] for e in after["items"]], ["JOURNAL_CLEARED"])


class SecurityTests(SystemTestCase):
    def test_gateway_requires_valid_token_and_hides_internal_api(self):
        s = self.s
        r = s.call("GET", "/api/v1/homes", check=False)
        self.assertEqual((r.status_code, r.headers["Content-Type"]), (401, "application/problem+json"))
        self.assertEqual(s.call("GET", "/api/v1/homes", token="not.a.token", check=False).status_code, 401)
        self.assertEqual(s.call("GET", "/internal/v1/events", user=self.user, check=False).status_code, 404)
        self.assertEqual(s.call("GET", f"/internal/v1/homes/{self.home}/rules", user=self.user, check=False).status_code, 404)
        self.assertEqual(s.call("GET", "/api/v1/unknown", user=self.user, check=False).status_code, 404)

    def test_user_id_header_from_client_is_ignored(self):
        r = self.s.call("GET", "/api/v1/homes", user=self.user, headers={"X-User-Id": "someone-else"}, check=False)
        self.assertEqual([h["id"] for h in r.json()["items"]], [self.home])

    def test_other_user_cannot_touch_foreign_home(self):
        device = self.s.add_device(self.user, self.home)
        intruder = "intruder-" + uuid.uuid4().hex[:6]
        h = self.home
        for path in (f"/api/v1/homes/{h}", f"/api/v1/homes/{h}/devices", f"/api/v1/homes/{h}/devices/{device}",
                     f"/api/v1/homes/{h}/rules", f"/api/v1/homes/{h}/readings/latest", f"/api/v1/homes/{h}/timers",
                     f"/api/v1/homes/{h}/active-actions", f"/api/v1/homes/{h}/journal"):
            self.assertEqual(self.s.call("GET", path, user=intruder).status_code, 403, path)
        self.assertEqual(self.s.send_reading(intruder, h, temperature=20).status_code, 403)
        self.assertEqual(self.s.call("GET", f"/api/v1/homes/{uuid.uuid4()}", user=intruder).status_code, 404)

    def test_rate_limit_returns_429(self):
        import importlib.util
        from tests.support.paths import ROOT
        spec = importlib.util.spec_from_file_location("gw_rl", ROOT / "services" / "gateway" / "app.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        app = mod.create_app({"rate_limit": 2, "upstreams": {"home": "http://127.0.0.1:9"}})
        client = app.test_client()
        token = client.post("/dev/token", json={"username": "x"}).get_json()["access_token"]
        codes = [client.get("/api/v1/homes", headers={"Authorization": f"Bearer {token}"}).status_code for _ in range(3)]
        self.assertEqual(codes, [502, 502, 429])  # первые два дошли до (недоступного) сервиса, третий остановлен лимитом

    def test_every_service_returns_problem_details_for_unknown_route(self):
        for name in ("home", "rules", "telemetry", "automation", "journal", "gateway"):
            r = requests.get(self.s.url[name] + "/no/such/route")
            self.assertEqual(r.status_code, 404, name)
            self.assertEqual(r.headers["Content-Type"], "application/problem+json", name)
            self.assertTrue({"type", "title", "status", "traceId"} <= set(r.json()), name)


if __name__ == "__main__":
    unittest.main()
