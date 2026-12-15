"""Идентификация пользователя и проверка доступа к дому.

Gateway проверяет JWT и передаёт сервисам заголовок X-User-Id. Сервисы JWT не разбирают.
Чтобы не ходить за владельцем дома в home-service при каждом запросе, у сервисов есть
локальная копия «дом -> владелец, часовой пояс», которая пополняется событием home.home-created.
"""
from flask import request

from .problem import forbidden, not_found, unauthorized


def current_user_id() -> str:
    user = request.headers.get("X-User-Id")
    if not user:
        raise unauthorized()
    return user


class HomeAccess:
    def __init__(self, db):
        self.db = db
        db.executescript(
            """CREATE TABLE IF NOT EXISTS home_access (
                   home_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, timezone TEXT NOT NULL);"""
        )

    def add(self, home_id: str, owner_id: str, timezone: str):
        self.db.execute("INSERT OR REPLACE INTO home_access VALUES (?,?,?)", (home_id, owner_id, timezone))

    def remove(self, home_id: str):
        self.db.execute("DELETE FROM home_access WHERE home_id=?", (home_id,))

    def get(self, home_id: str):
        return self.db.one("SELECT * FROM home_access WHERE home_id=?", (home_id,))

    def require(self, home_id: str, user_id: str) -> dict:
        """404, если о доме ещё не знаем; 403, если дом чужой."""
        row = self.get(home_id)
        if not row:
            raise not_found("Дом не найден")
        if row["owner_id"] != user_id:
            raise forbidden()
        return row
