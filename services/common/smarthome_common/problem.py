"""Единая модель ошибок (RFC 9457 / Problem Details) для всех сервисов."""
import uuid

from flask import g, jsonify, make_response, request

PROBLEM_BASE = "https://smarthome.example/problems/"


class ApiError(Exception):
    """Ошибка, которую обработчик превращает в ответ application/problem+json."""

    def __init__(self, status: int, slug: str, title: str, detail: str | None = None, **extra):
        super().__init__(detail or title)
        self.status, self.slug, self.title, self.detail, self.extra = status, slug, title, detail, extra


def problem_response(status: int, slug: str, title: str, detail: str | None = None, **extra):
    body = {"type": PROBLEM_BASE + slug, "title": title, "status": status}
    if detail:
        body["detail"] = detail
    body["instance"] = request.path
    body["traceId"] = getattr(g, "trace_id", None) or uuid.uuid4().hex
    body.update(extra)
    resp = make_response(jsonify(body), status)
    resp.headers["Content-Type"] = "application/problem+json"
    return resp


# Короткие конструкторы для типовых ошибок --------------------------------------------

def not_found(detail="Объект с указанным идентификатором не существует"):
    return ApiError(404, "not-found", "Не найдено", detail)


def forbidden(detail="Дом не принадлежит текущему пользователю"):
    return ApiError(403, "forbidden", "Доступ запрещён", detail)


def unauthorized(detail="Токен отсутствует или просрочен"):
    return ApiError(401, "unauthorized", "Не авторизован", detail)


def bad_request(detail):
    return ApiError(400, "bad-request", "Некорректный запрос", detail)


def conflict(slug, title, detail, **extra):
    return ApiError(409, slug, title, detail, **extra)


def unavailable(detail="Зависимый сервис недоступен"):
    return ApiError(503, "dependency-unavailable", "Сервис временно недоступен", detail)
