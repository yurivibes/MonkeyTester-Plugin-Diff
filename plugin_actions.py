"""Action outcomes and the action/param schema of the MonkeyTester plugin API
(PLUGIN_API.md, contract_version 1): the exceptions an action raises to end its job,
HttpError, Param/Action and request param validation. Split out of plugin_server.py,
which re-exports every name here.

Standard library only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field


# ───────────────────────────── action outcomes ─────────────────────────────


class ActionFailed(Exception):
    """The action ran but the result was wrong (a test failure) -> state `failed`."""

    def __init__(self, message: str, code: str = "failed", result=None):
        super().__init__(message)
        self.code = code
        self.result = result


class ActionError(Exception):
    """The plugin couldn't run the action (bad input) -> state `error`."""

    def __init__(self, message: str, code: str = "plugin_error", result=None):
        super().__init__(message)
        self.code = code
        self.result = result


class JobTimeout(Exception):
    """Raised inside an action when its deadline passes -> state `timeout`."""


class JobCancelled(Exception):
    """Raised inside an action after POST /jobs/<id>/cancel -> state `cancelled`."""


class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


# ───────────────────────────── action schema ─────────────────────────────


@dataclass
class Param:
    type: str  # string | int | float | bool | enum | path | json
    description: str = ""
    required: bool = False
    default: object = None
    values: list | None = None  # for enum
    # Runner-supplied param (PLUGIN_API.md `source`): MonkeyTester fills it
    # itself before starting the job; the test author never writes it.
    source: str | None = None
    # Optional hint for a source param: when the runner needs to fill it.
    when: str | None = None

    def to_json(self):
        out = {"type": self.type, "required": self.required}
        if self.description:
            out["description"] = self.description
        if self.default is not None:
            out["default"] = self.default
        if self.values is not None:
            out["values"] = list(self.values)
        if self.source is not None:
            out["source"] = self.source
        if self.when is not None:
            out["when"] = self.when
        return out


@dataclass
class Action:
    name: str
    description: str
    run: object  # callable(ctx: JobContext, params: dict) -> dict | None
    params: dict = field(default_factory=dict)  # name -> Param
    default_timeout_ms: int = 30_000
    needs_device: bool = False

    def to_json(self):
        return {
            "name": self.name,
            "description": self.description,
            "params": {k: p.to_json() for k, p in self.params.items()},
            "default_timeout_ms": self.default_timeout_ms,
            "needs_device": self.needs_device,
        }


def _coerce(name: str, p: Param, value, resolve_path):
    """Validate/coerce one param value. Strings are accepted for every type so
    test steps (`key=value`) work without the client knowing the schema."""
    t = p.type
    try:
        if t == "string":
            if not isinstance(value, str):
                raise ValueError("expected a string")
            return value
        if t == "int":
            if isinstance(value, bool):
                raise ValueError("expected an integer")
            if isinstance(value, str):
                value = int(value.strip(), 0)
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            if not isinstance(value, int):
                raise ValueError("expected an integer")
            return value
        if t == "float":
            if isinstance(value, bool):
                raise ValueError("expected a number")
            if isinstance(value, str):
                value = float(value.strip())
            if not isinstance(value, (int, float)):
                raise ValueError("expected a number")
            return float(value)
        if t == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on"):
                return True
            if isinstance(value, str) and value.strip().lower() in ("0", "false", "no", "off"):
                return False
            raise ValueError("expected a boolean")
        if t == "enum":
            if value not in (p.values or []):
                raise ValueError(f"expected one of {p.values}")
            return value
        if t == "path":
            if not isinstance(value, str) or not value:
                raise ValueError("expected a path")
            return resolve_path(value)
        if t == "json":
            if isinstance(value, str):
                try:
                    return json.loads(value)
                except json.JSONDecodeError:
                    return value
            return value
    except HttpError:
        raise
    except (ValueError, TypeError) as e:
        raise HttpError(400, "bad_request", f"param {name!r}: {e}") from None
    raise HttpError(500, "internal", f"param {name!r} has unknown type {t!r}")


def validate_params(action: Action, params: dict, resolve_path) -> dict:
    if not isinstance(params, dict):
        raise HttpError(400, "bad_request", "params must be an object")
    unknown = sorted(set(params) - set(action.params))
    if unknown:
        raise HttpError(400, "bad_request",
                        f"unknown param(s) for {action.name}: {', '.join(unknown)}")
    out = {}
    for name, p in action.params.items():
        if name in params and params[name] is not None:
            out[name] = _coerce(name, p, params[name], resolve_path)
        elif p.required:
            raise HttpError(400, "bad_request", f"missing required param {name!r}")
        else:
            out[name] = p.default
    return out
