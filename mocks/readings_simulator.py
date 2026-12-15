"""Мок «Источника показаний»: имитирует датчики дома и шлёт показания через API Gateway.

Примеры:
  python mocks/readings_simulator.py --user anna --home <homeId> --count 10 --interval 3
  python mocks/readings_simulator.py --user anna --home <homeId> --manual temperature=27 humidity=40 motion=true
"""
import argparse
import random
import time
import uuid

import requests


def parse_manual(pairs):
    out = {}
    for pair in pairs:
        key, value = pair.split("=", 1)
        out[key] = value.lower() == "true" if key == "motion" else (int(value) if key == "light" else float(value))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gateway", default="http://localhost:8080")
    ap.add_argument("--user", required=True, help="имя пользователя (мок Keycloak выдаст токен)")
    ap.add_argument("--home", required=True, help="идентификатор дома")
    ap.add_argument("--interval", type=float, default=3.0, help="пауза между показаниями, с (как в прототипе)")
    ap.add_argument("--count", type=int, default=10, help="сколько показаний отправить")
    ap.add_argument("--manual", nargs="+", metavar="МЕТРИКА=ЗНАЧЕНИЕ", help="отправить одно показание вручную")
    a = ap.parse_args()

    token = requests.post(f"{a.gateway}/dev/token", json={"username": a.user}, timeout=5).json()["access_token"]
    url = f"{a.gateway}/api/v1/homes/{a.home}/readings"

    def send(source, values):
        r = requests.post(url, json={"source": source, **values}, timeout=5, headers={
            "Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid.uuid4())})
        print(f"{r.status_code} {source:10} {values}")
        if r.status_code != 201:
            print("   ", r.text)

    if a.manual:
        return send("manual", parse_manual(a.manual))
    temp, hum, light = 22.0, 50.0, 50
    for _ in range(a.count):  # «случайное блуждание» значений, как симуляция в прототипе
        temp = round(min(35, max(15, temp + random.uniform(-1, 1.5))), 1)
        hum = round(min(80, max(20, hum + random.uniform(-3, 3))), 1)
        light = min(100, max(0, light + random.randint(-8, 8)))
        send("simulation", {"temperature": temp, "humidity": hum, "light": light, "motion": random.random() < 0.3})
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
