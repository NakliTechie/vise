"""Bounded candidate JSON frames; no operator configuration belongs here."""
from __future__ import annotations

import base64
import json
import re

REQUEST_BYTES = 2 * 1048576
RESPONSE_BYTES = 16 * 1048576
ID = re.compile(r"[0-9a-f]{32}\Z")
CID = re.compile(r"sha256:[0-9a-f]{64}\Z")


class CustomerError(ValueError):
    def __init__(self, code="invalid-request", message="Request refused"):
        self.code, self.message = code, message
        super().__init__(message)


def fields(value, names):
    if type(value) is not dict or set(value) != set(names):
        raise CustomerError()
    return value


def identifier(value, pattern=ID):
    if type(value) is not str or not pattern.fullmatch(value):
        raise CustomerError()
    return value


def un64(value, maximum):
    if type(value) is not str or len(value) > 4 * ((maximum + 2) // 3):
        raise CustomerError()
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, UnicodeError) as error:
        raise CustomerError() from error
    if len(data) > maximum or base64.b64encode(data).decode("ascii") != value:
        raise CustomerError()
    return data


def b64(data):
    return base64.b64encode(data).decode("ascii")


def decode(data, maximum=REQUEST_BYTES):
    if type(data) is not bytes or len(data) > maximum or not data.endswith(b"\n") or b"\n" in data[:-1]:
        raise CustomerError("invalid-frame", "One bounded JSON line is required")

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise CustomerError()
            value[key] = item
        return value

    def constant(_):
        raise CustomerError()

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise CustomerError("invalid-frame", "One bounded JSON line is required") from error


def encode(value, maximum=RESPONSE_BYTES):
    # Early size admission, including ASCII JSON escaping, avoids first
    # materializing an over-limit string/frame. Only protocol JSON types exist.
    remaining = maximum - 1

    def take(size):
        nonlocal remaining
        remaining -= size
        if remaining < 0:
            raise CustomerError("output-limit", "Public response exceeds its bound")

    def string(text):
        take(2)
        for char in text:
            code = ord(char)
            take(2 if char in '\"\\\b\f\n\r\t' else
                 6 if code < 32 or code > 126 and code <= 0xffff else
                 12 if code > 0xffff else 1)

    def count(item, depth=0):
        if depth > 32:
            raise CustomerError()
        if item is None:
            take(4)
        elif type(item) is bool:
            take(4 if item else 5)
        elif type(item) is int:
            if not -(1 << 63) <= item < (1 << 63):
                raise CustomerError()
            take(len(str(item)))
        elif type(item) is str:
            string(item)
        elif type(item) is list:
            take(2)
            for index, child in enumerate(item):
                if index:
                    take(1)
                count(child, depth + 1)
        elif type(item) is dict:
            take(2)
            for index, (key, child) in enumerate(item.items()):
                if type(key) is not str:
                    raise CustomerError()
                if index:
                    take(1)
                string(key)
                take(1)
                count(child, depth + 1)
        else:
            raise CustomerError()

    count(value)
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")


def public_decision(value):
    # Runtime decisions are trusted INTERNAL values, not public JSON. Never
    # expose binding.root, _reply, native diagnostics or private receipt data.
    names = {"v", "vise_exit", "verdict", "next_action", "classes", "unmet_ids",
             "passing_unaccepted_ids", "metrics_checked"}
    if type(value) is not dict or not names <= value.keys():
        raise CustomerError("operation-refused", "Runtime result is unavailable")
    result = {key: value[key] for key in names}
    if (type(result["v"]) is not int or result["v"] != 1
            or type(result["vise_exit"]) is not int or result["vise_exit"] not in range(7)
            or result["verdict"] not in ("green", "red", "indeterminate")
            or result["next_action"] not in ("proceed", "revert", "fix_probe", "human", "record_first", "quarantine_ack", "fix_invocation", "build")
            or type(result["metrics_checked"]) is not bool):
        raise CustomerError("operation-refused", "Runtime result is unavailable")
    for key in ("classes", "unmet_ids", "passing_unaccepted_ids"):
        if type(result[key]) is not list or len(result[key]) > 10000:
            raise CustomerError("operation-refused", "Runtime result is unavailable")
        if any(type(item) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", item) is None for item in result[key]):
            raise CustomerError("operation-refused", "Runtime result is unavailable")
    return result
