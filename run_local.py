"""Локальный запуск всей системы без Docker: мок-брокер, 5 сервисов и Gateway отдельными процессами.

    python run_local.py          # запустить всё, Ctrl+C останавливает
    python run_local.py --data   # хранить БД в папке data/ (по умолчанию БД в памяти: чистый старт)
"""
import argparse
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
PORTS = {"broker": 8090, "home": 8001, "rules": 8002, "telemetry": 8003, "automation": 8004, "journal": 8005,
         "gateway": 8080}
SCRIPTS = {"broker": "mocks/broker/app.py", "home": "services/home-service/app.py",
           "rules": "services/rules-service/app.py", "telemetry": "services/telemetry-service/app.py",
           "automation": "services/automation-service/app.py", "journal": "services/journal-service/app.py",
           "gateway": "services/gateway/app.py"}


def url(name):
    return f"http://localhost:{PORTS[name]}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", action="store_true", help="хранить БД в папке data/")
    args = ap.parse_args()
    if args.data:
        (ROOT / "data").mkdir(exist_ok=True)

    base_env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "BROKER_URL": url("broker"),
                "HOME_URL": url("home"), "RULES_URL": url("rules"), "TELEMETRY_URL": url("telemetry"),
                "AUTOMATION_URL": url("automation"), "JOURNAL_URL": url("journal"), "TIMER_TICK": "1", "EVAL_INTERVAL": "30", "SNAPSHOT_MAX_AGE": "6",
                "LOG_LEVEL": os.environ.get("LOG_LEVEL", "INFO")}
    procs = []
    for name, script in SCRIPTS.items():
        env = {**base_env, "PORT": str(PORTS[name]), "SELF_URL": url(name)}
        if args.data and name not in ("broker", "gateway"):
            env["DB_PATH"] = str(ROOT / "data" / f"{name}.db")
        p = subprocess.Popen([sys.executable, str(ROOT / script)], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        procs.append(p)

        def pump(proc=p, label=name):
            for line in proc.stdout:
                print(f"[{label:10}] {line.rstrip()}", flush=True)

        threading.Thread(target=pump, daemon=True).start()

    try:
        for name in PORTS:  # ждём готовности
            for _ in range(60):
                try:
                    requests.get(url(name) + "/health", timeout=1)
                    break
                except requests.RequestException:
                    time.sleep(0.5)
            else:
                raise SystemExit(f"{name} не запустился")
        print("\nСистема запущена. Gateway: http://localhost:8080  (Ctrl+C для остановки)\n", flush=True)
        while all(p.poll() is None for p in procs):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()
