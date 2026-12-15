"""Идемпотентность по заголовку Idempotency-Key.

Схема использования в обработчике:
    replay = idem.lookup(key, scope, body)          # быстрый путь: уже выполняли?
    if replay: return replay
    ... внешние вызовы ...
    with db.transaction():
        replay = idem.lookup(key, scope, body)       # повторная проверка (гонка двух одинаковых запросов)
        if replay: return replay
        ... запись данных ...
        idem.store(key, scope, body, status, response)  # результат пишется в той же транзакции
"""
import hashlib
import json

from .clock import Clock
from .problem import conflict

TTL_SECONDS = 24 * 3600


def body_hash(body) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Idempotency:
    def __init__(self, db, clock: Clock | None = None):
        self.db, self.clock = db, clock or Clock()
        db.executescript(
            """CREATE TABLE IF NOT EXISTS idempotency_keys (
                   key TEXT NOT NULL, scope TEXT NOT NULL, request_hash TEXT NOT NULL,
                   status INTEGER NOT NULL, response TEXT, created_at REAL NOT NULL,
                   PRIMARY KEY (key, scope));"""
        )

    def lookup(self, key: str, scope: str, body):
        """Вернёт (status, response) прежнего результата, None если ключ новый.

        Тот же ключ с другим телом запроса = ошибка клиента, 409.
        """
        row = self.db.one("SELECT * FROM idempotency_keys WHERE key=? AND scope=?", (key, scope))
        if not row:
            return None
        if self.clock.now().timestamp() - row["created_at"] > TTL_SECONDS:
            self.db.execute("DELETE FROM idempotency_keys WHERE key=? AND scope=?", (key, scope))
            return None
        if row["request_hash"] != body_hash(body):
            raise conflict("idempotency-key-reuse", "Конфликт",
                           "Idempotency-Key уже использован с другим телом запроса")
        return row["status"], (json.loads(row["response"]) if row["response"] else None)

    def store(self, key: str, scope: str, body, status: int, response):
        self.db.execute(
            "INSERT OR REPLACE INTO idempotency_keys VALUES (?,?,?,?,?,?)",
            (key, scope, body_hash(body), status,
             json.dumps(response, ensure_ascii=False) if response is not None else None,
             self.clock.now().timestamp()),
        )


def run_idempotent(idem: Idempotency, key: str, scope: str, body, work, prepare=None):
    """Выполняет операцию ровно один раз для данного ключа.

    prepare() выполняется вне транзакции (внешние вызовы); work(prepared) выполняется в транзакции
    и возвращает (status, response). Результат сохраняется вместе с данными.
    Возвращает (status, response, replayed).
    """
    replay = idem.lookup(key, scope, body)
    if replay:
        return replay[0], replay[1], True
    prepared = prepare() if prepare else None
    with idem.db.transaction():
        replay = idem.lookup(key, scope, body)  # две одинаковые параллельные операции: выигрывает первая
        if replay:
            return replay[0], replay[1], True
        status, response = work(prepared)
        idem.store(key, scope, body, status, response)
    return status, response, False


def json_response(status: int, body, replayed: bool = False):
    from flask import jsonify

    resp = jsonify(body)
    resp.status_code = status
    if replayed:
        resp.headers["Idempotent-Replay"] = "true"
    return resp
