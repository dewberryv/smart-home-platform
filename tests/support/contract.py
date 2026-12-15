"""Проверка ответов сервисов на соответствие OpenAPI-спецификациям из лабораторной №3 (контракт-first).

Мини-валидатор без внешних библиотек: поддерживает $ref, allOf/oneOf/anyOf, type, enum, const, required,
properties, items, minimum/maximum, minLength/maxLength, pattern и форматы uuid / date-time.
"""
import re
import uuid
from datetime import datetime
from pathlib import Path

import yaml

API_DIR = Path(__file__).resolve().parents[2] / "api"


class ContractError(AssertionError):
    pass


class Contract:
    def __init__(self):
        self.specs = {p.stem: yaml.safe_load(p.read_text(encoding="utf-8")) for p in API_DIR.glob("*.yaml")}
        self._templates = []  # (method, regex, template, spec)
        for spec in self.specs.values():
            for template, item in spec["paths"].items():
                rx = re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", template) + "$")
                for method in item:
                    if method != "parameters":
                        self._templates.append((method.upper(), rx, template, spec))

    def find(self, method: str, path: str):
        """Подходящий шаблон пути; при нескольких совпадениях побеждает «статический»
        (/rules/conflicts важнее /rules/{ruleId}), как и в самом Flask."""
        matches = [(template.count("{"), template, spec) for m, rx, template, spec in self._templates
                   if m == method.upper() and rx.match(path)]
        if not matches:
            return None, None, None
        _, template, spec = min(matches, key=lambda x: x[0])
        return template, spec["paths"][template][method.lower()], spec

    def check_response(self, method: str, path: str, status: int, content_type: str, body):
        template, op, spec = self.find(method, path)
        if op is None:
            raise ContractError(f"{method} {path}: такого эндпоинта нет в контракте")
        resp = op["responses"].get(str(status))
        if resp is None:
            raise ContractError(f"{method} {template}: код ответа {status} не описан в контракте")
        if "$ref" in resp:
            resp = self._resolve(spec, resp["$ref"])
        content = resp.get("content")
        if not content:
            if body not in (None, "", b""):
                raise ContractError(f"{method} {template} {status}: по контракту тела быть не должно")
            return
        media = content_type.split(";")[0].strip()
        if media not in content:
            raise ContractError(f"{method} {template} {status}: тип {media} не описан (ждали {list(content)})")
        schema = content[media].get("schema")
        if schema and media != "text/plain":
            self._validate(spec, schema, body, f"{method} {template} {status}")

    def check_request_body(self, method: str, path: str, body):
        template, op, spec = self.find(method, path)
        if op and "requestBody" in op and body is not None:
            schema = op["requestBody"]["content"]["application/json"]["schema"]
            self._validate(spec, schema, body, f"{method} {template} (запрос)")

    # ------------------------------------------------------------------ валидатор
    @staticmethod
    def _resolve(spec, ref):
        node = spec
        for part in ref[2:].split("/"):
            node = node[part]
        return node

    def _validate(self, spec, schema, value, where):
        def fail(msg):
            raise ContractError(f"{where}: {msg}")

        def walk(s, v, path):
            if "$ref" in s:
                return walk(self._resolve(spec, s["$ref"]), v, path)
            for sub in s.get("allOf", []):
                walk(sub, v, path)
            if "oneOf" in s or "anyOf" in s:
                errors = []
                for sub in s.get("oneOf") or s.get("anyOf"):
                    try:
                        walk(sub, v, path)
                        break
                    except ContractError as e:
                        errors.append(str(e))
                else:
                    fail(f"{path}: не подходит ни один вариант схемы")
            if "const" in s and v != s["const"]:
                fail(f"{path}: ожидали {s['const']!r}, пришло {v!r}")
            if "enum" in s and v not in s["enum"]:
                fail(f"{path}: значение {v!r} не из списка {s['enum']}")
            t = s.get("type")
            checks = {"string": str, "boolean": bool, "array": list, "object": dict}
            if t == "integer" and (not isinstance(v, int) or isinstance(v, bool)):
                fail(f"{path}: ожидали integer, пришло {v!r}")
            if t == "number" and (not isinstance(v, (int, float)) or isinstance(v, bool)):
                fail(f"{path}: ожидали number, пришло {v!r}")
            if t in checks and not isinstance(v, checks[t]):
                fail(f"{path}: ожидали {t}, пришло {type(v).__name__}")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if "minimum" in s and v < s["minimum"]:
                    fail(f"{path}: {v} меньше минимума {s['minimum']}")
                if "maximum" in s and v > s["maximum"]:
                    fail(f"{path}: {v} больше максимума {s['maximum']}")
            if isinstance(v, str):
                if "minLength" in s and len(v) < s["minLength"]:
                    fail(f"{path}: строка короче {s['minLength']}")
                if "maxLength" in s and len(v) > s["maxLength"]:
                    fail(f"{path}: строка длиннее {s['maxLength']}")
                if "pattern" in s and not re.search(s["pattern"], v):
                    fail(f"{path}: {v!r} не соответствует шаблону")
                if s.get("format") == "uuid":
                    try:
                        uuid.UUID(v)
                    except ValueError:
                        fail(f"{path}: {v!r} не UUID")
                if s.get("format") == "date-time":
                    try:
                        datetime.fromisoformat(v.replace("Z", "+00:00"))
                    except ValueError:
                        fail(f"{path}: {v!r} не дата-время")
            if isinstance(v, dict):
                for req in s.get("required", []):
                    if req not in v:
                        fail(f"{path}: нет обязательного поля {req}")
                for key, sub in s.get("properties", {}).items():
                    if key in v:
                        walk(sub, v[key], f"{path}.{key}")
            if isinstance(v, list) and "items" in s:
                for i, item in enumerate(v):
                    walk(s["items"], item, f"{path}[{i}]")

        walk(schema, value, "$")
