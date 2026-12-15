"""Подключает исходники сервисов к sys.path (папки сервисов содержат дефис, как обычные пакеты их не импортировать)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for sub in ("services/common", "services/rules-service", "services/automation-service", "mocks/broker"):
    path = str(ROOT / sub)
    if path not in sys.path:
        sys.path.insert(0, path)
