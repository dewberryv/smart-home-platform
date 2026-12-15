"""Локальный аналог CI-пайплайна: те же проверки, что в .github/workflows/ci.yml, на вашем компьютере.

    python scripts/ci_local.py                # всё, что возможно (Docker-этапы пропускаются, если Docker нет)
    python scripts/ci_local.py --no-docker    # только проверки и тесты
    python scripts/ci_local.py --skip-build   # без сборки образов

Этапы: 1) синтаксис Python  2) модульные тесты  3) интеграционные тесты (с покрытием, если установлен coverage)
       4) проверка docker-compose  5) сборка образов и проверка /health  6) дымовой тест на docker compose
"""
import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGES = [("gateway", "services/gateway", "gateway", 8080), ("home-service", "services/home-service", "home-service", 8001),
          ("telemetry-service", "services/telemetry-service", "telemetry-service", 8003),
          ("rules-service", "services/rules-service", "rules-service", 8002),
          ("automation-service", "services/automation-service", "automation-service", 8004),
          ("journal-service", "services/journal-service", "journal-service", 8005),
          ("mock-broker", "mocks/broker", "mock-broker", 8090)]
results = []


def step(title):
    print(f"\n{'=' * 70}\n▶ {title}\n{'=' * 70}", flush=True)


def run(cmd, **kw):
    print("$", " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=ROOT, **kw).returncode


def record(name, ok, note=""):
    results.append((name, ok, note))
    print(("✔ " if ok else "✘ ") + name + (f" ({note})" if note else ""), flush=True)
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-docker", action="store_true")
    ap.add_argument("--skip-build", action="store_true")
    a = ap.parse_args()
    py = sys.executable

    step("1. Проверка синтаксиса Python")
    record("синтаксис", run([py, "-m", "compileall", "-q", "services", "mocks", "scripts", "tests", "run_local.py"]) == 0)

    step("2. Модульные тесты")
    record("модульные тесты", run([py, "-m", "unittest", "discover", "-s", "tests/unit", "-t", ".", "-v"]) == 0)

    step("3. Интеграционные тесты")
    have_cov = subprocess.run([py, "-c", "import coverage"], capture_output=True).returncode == 0
    if have_cov:
        ok = run([py, "-m", "coverage", "run", "--source=services,mocks", "-m", "unittest", "discover",
                  "-s", "tests/integration", "-t", ".", "-v"]) == 0
        run([py, "-m", "coverage", "report", "--skip-empty"])
    else:
        print("(coverage не установлен: pip install -r requirements-dev.txt даст отчёт о покрытии)")
        ok = run([py, "-m", "unittest", "discover", "-s", "tests/integration", "-t", ".", "-v"]) == 0
    record("интеграционные тесты", ok)

    docker = shutil.which("docker")
    if a.no_docker or not docker:
        print("\nDocker-этапы пропущены" + (" (Docker не найден)" if not docker and not a.no_docker else ""))
    else:
        step("4. Проверка файлов docker-compose")
        record("docker-compose.yml", run([docker, "compose", "config", "-q"]) == 0)
        record("docker-compose.staging.yml", run(
            [docker, "compose", "-f", "docker-compose.yml", "-f", "docker-compose.staging.yml", "config", "-q"],
            env={**__import__("os").environ, "REGISTRY_PREFIX": "ghcr.io/test/smart-home", "IMAGE_TAG": "ci"}) == 0)
        if not a.skip_build:
            step("5. Сборка образов и проверка /health")
            for name, directory, svc_name, port in IMAGES:
                built = run([docker, "build", "-f", "services/Dockerfile", "--build-arg", f"SERVICE_DIR={directory}",
                             "--build-arg", f"SERVICE_NAME={svc_name}", "-t", f"smart-home/{name}:ci", "."]) == 0
                healthy = False
                if built:
                    run([docker, "rm", "-f", "ci-smoke"], capture_output=True)
                    run([docker, "run", "-d", "--name", "ci-smoke", "-e", f"PORT={port}", "-p", f"{port}:{port}",
                         f"smart-home/{name}:ci"], capture_output=True)
                    import urllib.request
                    for _ in range(30):
                        try:
                            healthy = urllib.request.urlopen(f"http://localhost:{port}/health", timeout=2).status == 200
                            break
                        except Exception:  # noqa: BLE001
                            time.sleep(1)
                    run([docker, "rm", "-f", "ci-smoke"], capture_output=True)
                record(f"образ {name}", built and healthy, "собран, /health отвечает" if healthy else "ошибка")
            step("6. Дымовой тест на docker compose")
            up = run([docker, "compose", "up", "-d", "--build"]) == 0
            smoke = up and run([py, "scripts/smoke_test.py", "--timeout", "120"]) == 0
            run([docker, "compose", "down", "-v"])
            record("дымовой тест", smoke)

    print("\n" + "=" * 70 + "\nИТОГ\n" + "=" * 70)
    for name, ok, note in results:
        print(("✔ " if ok else "✘ ") + name)
    sys.exit(0 if all(ok for _, ok, _ in results) else 1)


if __name__ == "__main__":
    main()
