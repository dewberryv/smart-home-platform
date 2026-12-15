"""Демонстрация сценариев на запущенной системе (python run_local.py в другом окне).

    python scripts/demo.py            # успешный сценарий + сценарий со сбоем и компенсацией + потерянный ответ
    python scripts/demo.py --expiry   # дополнительно дождаться истечения таймера (около 1 минуты)

Всё идёт ТОЛЬКО через API Gateway; исключение: включение имитации отказа напрямую в home-service
(это тестовый эндпоинт, он не входит в контракт).
"""
import argparse
import sys
import time
import uuid

import requests

GATEWAY, HOME = "http://localhost:8080", "http://localhost:8001"
S = requests.Session()
TOKEN = None


def api(method, path, **kw):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if method == "POST":
        headers["Idempotency-Key"] = str(uuid.uuid4())
    return S.request(method, GATEWAY + path, headers=headers, timeout=15, **kw)


def wait(predicate, what, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            value = predicate()
            if value:
                return value
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
    sys.exit(f"НЕ ДОЖДАЛИСЬ: {what}")


def title(text):
    print(f"\n{'=' * 78}\n{text}\n{'=' * 78}")


def say(text):
    print(f"  {text}")


def new_home(label):
    home = api("POST", "/api/v1/homes", json={"name": label, "timezone": "Europe/Berlin"}).json()["id"]
    # ждём, пока события home.home-created дойдут до сервисов (согласованность «в конечном счёте»)
    for part in ("rules", "timers", "journal", "readings"):
        wait(lambda p=part: api("GET", f"/api/v1/homes/{home}/{p}").status_code == 200, f"{part} знает про дом")
    return home


def setup(label, timer=1):
    home = new_home(label)
    dev = api("POST", f"/api/v1/homes/{home}/devices", json={"type": "air_conditioner", "name": "Кондиционер"}).json()["id"]
    r = api("POST", f"/api/v1/homes/{home}/rules", json={
        "deviceId": dev, "action": "turn_on", "conditions": {"temperature": ">25"}, "timerMinutes": timer})
    suffix = f" на {timer} мин" if timer else " без таймера"
    say(f"дом {home[:8]}, устройство {dev[:8]}, правило «температура >25 -> включить{suffix}»: HTTP {r.status_code}")
    wait(lambda: any(e["type"] == "RULE_CREATED" for e in journal(home)), "automation узнал о правиле")
    time.sleep(0.3)
    return home, dev


def state(home, dev):
    return api("GET", f"/api/v1/homes/{home}/devices/{dev}").json()["state"]


def action(home, dev):
    items = api("GET", f"/api/v1/homes/{home}/active-actions").json()["items"]
    return next((a for a in items if a["deviceId"] == dev), None)


def journal(home):
    return api("GET", f"/api/v1/homes/{home}/journal", params={"size": 100}).json()["items"]


def show_journal(home):
    say("журнал (от старых к новым):")
    for e in reversed(journal(home)):
        say(f"  {e['type']:22} {e['message']}   corr={e.get('correlationId', '-')[:8]}")


def faults(mode):
    requests.post(HOME + "/internal/v1/_faults", json={"mode": mode, "delaySeconds": 0}, timeout=5)


def reading(home, temp):
    r = api("POST", f"/api/v1/homes/{home}/readings", json={"source": "simulation", "temperature": temp,
                                                            "humidity": 45, "light": 60, "motion": False})
    say(f"показание температура={temp}: HTTP {r.status_code}")


def main():
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--expiry", action="store_true", help="дождаться истечения таймера (около минуты)")
    args = ap.parse_args()
    TOKEN = S.post(GATEWAY + "/dev/token", json={"username": "demo"}).json()["access_token"]
    faults("none")

    title("СЦЕНАРИЙ 1. Успешный сквозной путь: показание -> правило -> команда устройству -> журнал")
    home, dev = setup("Демо: успех")
    say(f"состояние устройства до показания: {state(home, dev)}")
    reading(home, 26.4)
    wait(lambda: state(home, dev) == "on", "устройство включилось")
    wait(lambda: (action(home, dev) or {}).get("status") == "APPLIED", "действие APPLIED")
    say(f"состояние устройства: {state(home, dev)}; действие автоматики: {action(home, dev)['status']}")
    t = api("GET", f"/api/v1/homes/{home}/timers").json()["items"][0]
    say(f"таймер: {t['status']}, осталось {t['remainingSeconds']} с")
    wait(lambda: len(journal(home)) >= 4, "журнал получил события")
    show_journal(home)
    if args.expiry:
        say("ждём истечения таймера (около минуты)...")
        wait(lambda: state(home, dev) == "off", "таймер выключил устройство", timeout=150)
        wait(lambda: any(e["type"] == "TIMER_EXPIRED" for e in journal(home)), "TIMER_EXPIRED")
        say(f"таймер истёк, устройство вернулось в состояние: {state(home, dev)}")

    title("СЦЕНАРИЙ 2. Сбой на шаге «команда устройству»: повторы -> компенсация -> восстановление")
    home, dev = setup("Демо: сбой")
    faults("unavailable")
    say("home-service недоступен (имитация отказа)")
    reading(home, 27)
    wait(lambda: (action(home, dev) or {}).get("status") == "FAILED", "компенсация (FAILED)")
    faults("none")
    say(f"устройство: {state(home, dev)} (не тронуто); действие: {action(home, dev)['status']}; "
        f"таймеров: {len(api('GET', f'/api/v1/homes/{home}/timers').json()['items'])} (таймер отменён)")
    wait(lambda: any(e["type"] == "COMMAND_FAILED" for e in journal(home)), "COMMAND_FAILED в журнале")
    show_journal(home)
    say("home-service снова доступен, приходит следующее показание:")
    reading(home, 28)
    wait(lambda: state(home, dev) == "on", "повтор сработал")
    wait(lambda: (action(home, dev) or {}).get("status") == "APPLIED", "APPLIED")
    say(f"устройство: {state(home, dev)}; действие: {action(home, dev)['status']}")

    title("СЦЕНАРИЙ 3. Команда выполнена, но ответ потерян: идемпотентность не даёт сделать дубль")
    home, dev = setup("Демо: потерянный ответ", timer=None)
    faults("apply_then_fail_once")
    say("home-service выполнит первую команду, но вернёт 503 (ответ «потерялся»)")
    reading(home, 26)
    wait(lambda: state(home, dev) == "on", "устройство включилось")
    wait(lambda: (action(home, dev) or {}).get("status") == "APPLIED", "APPLIED после повтора")
    time.sleep(1.5)
    changes = [e for e in journal(home) if e["type"] == "DEVICE_STATE_CHANGED"]
    say(f"записей «состояние изменилось»: {len(changes)} (дубля нет); ошибок команды: "
        f"{len([e for e in journal(home) if e['type'] == 'COMMAND_FAILED'])}")
    show_journal(home)
    faults("none")
    print("\nДемонстрация завершена.")


if __name__ == "__main__":
    main()
