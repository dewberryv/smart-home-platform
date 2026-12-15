"""API Gateway (минимальная реализация вместо Kong) + мок Keycloak.

Что делает (как Kong в проекте):
  * единственная точка входа для клиента: маршрутизация /api/v1/... к нужному сервису;
  * проверка JWT (подпись HS256, срок действия) и передача сервисам заголовка X-User-Id;
  * ограничение частоты запросов на пользователя (rate limiting);
  * закрытые пути /internal/*: снаружи недоступны.
Мок Keycloak: POST /dev/token выдаёт JWT по имени пользователя (только для локальной проверки).
"""
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

_here = Path(__file__).resolve()
for _c in (_here.parents[1] / "common", _here.parents[2] / "services" / "common"):
    if (_c / "smarthome_common").is_dir():
        sys.path.insert(0, str(_c))
        break

import jwt  # noqa: E402
import requests  # noqa: E402
from flask import Response, g, jsonify, request  # noqa: E402

from smarthome_common.app_factory import make_app  # noqa: E402
from smarthome_common.problem import ApiError, bad_request, not_found, unauthorized  # noqa: E402

SUBPATH_TO_SERVICE = {"devices": "home", "rules": "rules", "readings": "telemetry", "timers": "automation",
                      "active-actions": "automation", "journal": "journal"}
PASS_REQUEST_HEADERS = ("content-type", "idempotency-key", "accept")
PASS_RESPONSE_HEADERS = ("content-type", "content-disposition", "idempotent-replay", "retry-after")


def service_for(path: str):
    """/api/v1/homes[/{id}] -> home; /api/v1/homes/{id}/<раздел>/... -> по разделу."""
    parts = path.strip("/").split("/")
    if parts[:3] != ["api", "v1", "homes"]:
        return None
    if len(parts) <= 4:
        return "home"
    return SUBPATH_TO_SERVICE.get(parts[4])


def create_app(overrides: dict | None = None):
    env = os.environ
    cfg = {"port": int(env.get("PORT", 8080)), "jwt_secret": env.get("JWT_SECRET", "dev-secret-change-me"),
           "rate_limit": int(env.get("RATE_LIMIT", 300)), "dev_token": env.get("ENABLE_DEV_TOKEN", "1") == "1",
           "timeout": float(env.get("UPSTREAM_TIMEOUT", 10)),
           "upstreams": {"home": env.get("HOME_URL", "http://localhost:8001"),
                         "rules": env.get("RULES_URL", "http://localhost:8002"),
                         "telemetry": env.get("TELEMETRY_URL", "http://localhost:8003"),
                         "automation": env.get("AUTOMATION_URL", "http://localhost:8004"),
                         "journal": env.get("JOURNAL_URL", "http://localhost:8005")}}
    for k, v in (overrides or {}).items():
        if k == "upstreams":
            cfg["upstreams"].update(v)
        else:
            cfg[k] = v

    app = make_app("gateway")
    window, lock = {}, threading.Lock()

    def rate_limit(user: str):
        now = time.time()
        with lock:
            start, count = window.get(user, (now, 0))
            if now - start >= 60:
                start, count = now, 0
            window[user] = (start, count + 1)
            if count + 1 > cfg["rate_limit"]:
                raise ApiError(429, "too-many-requests", "Слишком много запросов",
                               "Превышен лимит запросов в минуту", retryAfterSeconds=int(60 - (now - start)) + 1)

    @app.post("/dev/token")
    def dev_token():
        """Мок Keycloak: выдаёт токен любому имени. В реальной системе этим занимается Keycloak."""
        if not cfg["dev_token"]:
            raise not_found()
        name = (request.get_json(silent=True) or {}).get("username")
        if not isinstance(name, str) or not name.strip():
            raise bad_request("Нужно поле username")
        sub = str(uuid.uuid5(uuid.NAMESPACE_DNS, name.strip().lower()))
        exp = datetime.now(timezone.utc) + timedelta(hours=1)
        token = jwt.encode({"sub": sub, "preferred_username": name.strip(), "exp": exp}, cfg["jwt_secret"],
                           algorithm="HS256")
        return jsonify({"access_token": token, "token_type": "Bearer", "expires_in": 3600, "sub": sub})

    @app.route("/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def proxy(path):
        full = "/" + path
        if full.startswith("/internal/") or full == "/internal":
            raise not_found()  # внутренние эндпоинты снаружи не существуют
        service = service_for(full)
        if service is None:
            raise not_found("Такого пути нет")
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise unauthorized("Нужен заголовок Authorization: Bearer <токен>")
        try:
            claims = jwt.decode(header[7:], cfg["jwt_secret"], algorithms=["HS256"], options={"require": ["sub", "exp"]})
        except jwt.PyJWTError:
            raise unauthorized()
        user = claims["sub"]
        rate_limit(user)

        headers = {k: v for k, v in request.headers.items() if k.lower() in PASS_REQUEST_HEADERS}
        headers.update({"X-User-Id": user, "X-Request-Id": g.trace_id, "X-Correlation-Id": g.correlation_id})
        url = cfg["upstreams"][service] + full
        try:
            r = requests.request(request.method, url, params=request.args, headers=headers, data=request.get_data(),
                                 timeout=cfg["timeout"], allow_redirects=False)
        except requests.Timeout:
            raise ApiError(504, "gateway-timeout", "Сервис не ответил вовремя", f"Сервис {service} не ответил")
        except requests.RequestException:
            raise ApiError(502, "bad-gateway", "Сервис недоступен", f"Сервис {service} недоступен")
        out = Response(r.content, status=r.status_code)
        for k, v in r.headers.items():
            if k.lower() in PASS_RESPONSE_HEADERS:
                out.headers[k] = v
        return out

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), threaded=True)
