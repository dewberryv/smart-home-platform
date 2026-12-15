"""Дымовой тест развёрнутой системы: используется на CD-этапе после деплоя в staging.

Проходит по самому короткому сквозному пути ТОЛЬКО через API Gateway:
токен -> дом -> устройство -> правило -> показание -> устройство включилось -> событие в журнале.
Код выхода 0 = система работает, 1 = что-то сломано (пайплайн тогда помечается упавшим).

    python scripts/smoke_test.py --gateway http://localhost:8080 --timeout 120
"""
import argparse
import sys
import time
import uuid

import requests


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default="http://localhost:8080")
    ap.add_argument("--timeout", type=float, default=120, help="сколько ждать запуска системы, с")
    a = ap.parse_args()
    session = requests.Session()

    def log(msg):
        print(f"[smoke] {msg}", flush=True)

    def wait(check, what, timeout=30.0):
        end = time.time() + timeout
        while time.time() < end:
            try:
                value = check()
                if value:
                    return value
            except requests.RequestException:
                pass
            time.sleep(0.5)
        raise SystemExit(f"[smoke] ОШИБКА: не дождались: {what}")

    # 1. Gateway поднялся
    wait(lambda: session.get(a.gateway + "/health", timeout=3).status_code == 200, "запуск Gateway", a.timeout)
    log("Gateway отвечает")

    token = session.post(a.gateway + "/dev/token", json={"username": "smoke"}, timeout=5).json()["access_token"]

    def api(method, path, **kw):
        headers = {"Authorization": f"Bearer {token}"}
        if method == "POST":
            headers["Idempotency-Key"] = str(uuid.uuid4())
        return session.request(method, a.gateway + path, headers=headers, timeout=10, **kw)

    # 2. Все сервисы отвечают через Gateway и знают про новый дом (события home.home-created дошли)
    r = api("POST", "/api/v1/homes", json={"name": "Smoke", "timezone": "Europe/Berlin"})
    assert r.status_code == 201, f"создание дома: {r.status_code} {r.text}"
    home = r.json()["id"]
    for part in ("rules", "timers", "journal", "readings"):
        wait(lambda p=part: api("GET", f"/api/v1/homes/{home}/{p}").status_code == 200, f"сервис «{part}» узнал о доме")
    log("все сервисы получили событие home.home-created")

    # 3. Сквозной сценарий
    dev = api("POST", f"/api/v1/homes/{home}/devices", json={"type": "fan", "name": "Вентилятор"}).json()["id"]
    r = api("POST", f"/api/v1/homes/{home}/rules",
            json={"deviceId": dev, "action": "turn_on", "conditions": {"temperature": ">25"}})
    assert r.status_code == 201, f"создание правила: {r.status_code} {r.text}"
    wait(lambda: any(e["type"] == "RULE_CREATED" for e in
                     api("GET", f"/api/v1/homes/{home}/journal").json()["items"]), "правило дошло до автоматизации")
    time.sleep(0.5)
    r = api("POST", f"/api/v1/homes/{home}/readings", json={"source": "simulation", "temperature": 27, "humidity": 40})
    assert r.status_code == 201, f"запись показания: {r.status_code} {r.text}"
    wait(lambda: api("GET", f"/api/v1/homes/{home}/devices/{dev}").json()["state"] == "on", "устройство включилось")
    log("показание -> правило -> команда -> устройство включено")
    wait(lambda: any(e["type"] == "RULE_FIRED" for e in
                     api("GET", f"/api/v1/homes/{home}/journal").json()["items"]), "запись RULE_FIRED в журнале")
    log("событие дошло до журнала")

    # 4. Безопасность: внутренний API снаружи недоступен, без токена не пускают
    assert session.get(a.gateway + "/internal/v1/events", timeout=5).status_code == 404, "/internal виден снаружи!"
    assert session.get(a.gateway + "/api/v1/homes", timeout=5).status_code == 401, "доступ без токена!"
    log("/internal закрыт, без токена 401")
    print("[smoke] ВСЁ В ПОРЯДКЕ")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"[smoke] ОШИБКА: {exc}")
        sys.exit(1)
