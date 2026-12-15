"""Создание Flask-приложения с общим поведением: логирование, trace id, единая модель ошибок."""
import logging
import os
import time
import uuid

from flask import Flask, g, jsonify, request
from werkzeug.exceptions import HTTPException

from .problem import ApiError, problem_response


def setup_logging(service: str):
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level, format=f"%(asctime)s %(levelname)-7s [{service}] %(name)s: %(message)s",
                        force=True)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def make_app(name: str) -> Flask:
    setup_logging(name)
    app = Flask(name)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    log = logging.getLogger("http")

    @app.before_request
    def start_request():
        g.t0 = time.time()
        g.trace_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        g.correlation_id = request.headers.get("X-Correlation-Id") or str(uuid.uuid4())

    @app.after_request
    def log_request(resp):
        resp.headers["X-Request-Id"] = getattr(g, "trace_id", "")
        if request.path != "/health":
            log.info("%s %s -> %s (%.0f мс) trace=%s", request.method, request.path, resp.status_code,
                     (time.time() - g.t0) * 1000, g.trace_id)
        return resp

    @app.errorhandler(ApiError)
    def handle_api_error(e: ApiError):
        return problem_response(e.status, e.slug, e.title, e.detail, **e.extra)

    @app.errorhandler(HTTPException)
    def handle_http_error(e: HTTPException):
        slugs = {404: ("not-found", "Не найдено"), 405: ("method-not-allowed", "Метод не поддерживается"),
                 415: ("unsupported-media-type", "Неподдерживаемый тип данных")}
        slug, title = slugs.get(e.code, ("http-error", e.name))
        return problem_response(e.code, slug, title, e.description)

    @app.errorhandler(Exception)
    def handle_unexpected(e: Exception):
        logging.getLogger("http").exception("необработанная ошибка")
        return problem_response(500, "internal-error", "Внутренняя ошибка сервиса",
                                "Обратитесь к администратору, указав traceId")

    @app.get("/health")
    def health():
        return jsonify({"status": "ok", "service": name})

    return app
