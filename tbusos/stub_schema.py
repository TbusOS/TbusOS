"""Parse peripheral stub configuration without binding sockets or starting workers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Pattern, Tuple, Union

try:
    import yaml
except ImportError:
    yaml = None


@dataclass(frozen=True)
class Framing:
    header_bytes: int
    endian: str
    includes_header: bool
    max_frame_bytes: int
    max_connections: int
    idle_timeout_ms: int


# Literal bytes, a checked request slice, or None for the running XOR.
Template = Tuple[Union[bytes, slice, None], ...]


@dataclass(frozen=True)
class Rule:
    name: str
    exact: Optional[bytes]
    regex: Optional[Pattern[str]]
    default: bool
    checks: Tuple[Tuple[int, bytes], ...]
    reply: bytes
    template: Template
    empty_frame: bool
    raw_reply: bool
    partial_bytes: Optional[int]
    delay: float
    chunk_bytes: Optional[int]
    chunk_delay: float
    disconnect: bool


@dataclass(frozen=True)
class Endpoint:
    name: str
    transport: str
    path: Optional[Path]
    host: str
    port: Optional[int]
    framing: Optional[Framing]
    rules: Tuple[Rule, ...]


def compute_lrc(data: bytes) -> int:
    lrc = 0
    for byte in data:
        lrc ^= byte
    return lrc


def encode_lrc_hex(hex_payload: str) -> bytes:
    payload = bytes.fromhex(hex_payload)
    return payload + bytes([compute_lrc(payload)])


def _mapping(value, field, allowed):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a mapping")
    for key in value:
        if key not in allowed:
            raise ValueError(f"{field}.{key} is not supported")
    return value


def _list(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    return value


def _string(value, field, *, nonempty=False):
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise ValueError(f"{field} must be a {'nonempty ' if nonempty else ''}string")
    try:
        value.encode()
    except UnicodeError as exc:
        raise ValueError(f"{field} must be valid UTF-8") from exc
    return value


def _integer(value, field, minimum=0, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        limit = f" and <= {maximum}" if maximum is not None else ""
        raise ValueError(f"{field} must be an integer >= {minimum}{limit}")
    return value


def _boolean(value, field):
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")
    return value


def _hex(value, field, *, nonempty=False):
    value = _string(value, field, nonempty=nonempty)
    try:
        return bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError(f"{field} must contain complete hexadecimal bytes") from exc


def _template(value, field) -> Template:
    parts = []
    for token in _string(value, field, nonempty=True).split():
        if token == "{lrc}":
            parts.append(None)
            continue
        match = re.fullmatch(r"\{req\[([0-9]+)(?::([0-9]+))?\]\}", token)
        if not match:
            parts.append(_hex(token, field))
            continue
        try:
            start = int(match[1])
            end = int(match[2]) if match[2] else start + 1
        except ValueError as exc:
            raise ValueError(f"{field} invalid request index") from exc
        if end < start:
            raise ValueError(f"{field} reversed request slice")
        parts.append(slice(start, end))
    return tuple(parts)


_LIMITS = {"max_connections", "idle_timeout_ms"}


def _framing(endpoint, field) -> Optional[Framing]:
    key = f"{field}.framing"
    options = _mapping(endpoint.get("framing", {"mode": "raw"}), key, _LIMITS | {
        "mode", "header_bytes", "endian", "includes_header", "max_frame_bytes",
    })
    if options.get("mode") == "raw":
        for extra in options.keys() - {"mode"}:
            raise ValueError(f"{key}.{extra} requires length_prefix")
        for extra in _LIMITS.intersection(endpoint):
            raise ValueError(f"{field}.{extra} requires length_prefix")
        return None
    if options.get("mode") != "length_prefix":
        raise ValueError(f"{key}.mode must be raw or length_prefix")
    width = options.get("header_bytes", 2)
    if type(width) is not int or width not in (2, 4):
        raise ValueError(f"{key}.header_bytes must be 2 or 4")
    endian = options.get("endian", "big")
    if endian not in ("big", "little"):
        raise ValueError(f"{key}.endian must be big or little")
    include = _boolean(options.get("includes_header", False), f"{key}.includes_header")
    default = 65535 - (width if include else 0)
    maximum = default if width == 2 else 16 * 1024 * 1024
    size = _integer(options.get("max_frame_bytes", default), f"{key}.max_frame_bytes", 1, maximum)

    def limit(name, fallback):
        if name in endpoint:
            if name in options:
                raise ValueError(f"{key}.{name} duplicates {field}.{name}")
            return _integer(endpoint[name], f"{field}.{name}", 1, 2**31 - 1)
        return _integer(options.get(name, fallback), f"{key}.{name}", 1, 2**31 - 1)

    return Framing(width, endian, include, size, limit("max_connections", 32),
                   limit("idle_timeout_ms", 60000))


_MATCH = ("match_hex", "match_text", "match_regex", "default")
_REPLY = ("reply_lrc_hex", "reply_hex", "reply_text")
_FRAMED = ("match_prefix_hex", "match_bytes", "reply_template_hex", "reply_empty_frame",
           "raw_reply", "reply_chunk_bytes", "reply_chunk_delay_ms")
_RULE_KEYS = set(_MATCH + _REPLY + _FRAMED) | {"name", "partial_bytes", "delay_ms", "disconnect"}


def _checks(raw, field):
    checks = []
    if "match_prefix_hex" in raw:
        checks.append((0, _hex(raw["match_prefix_hex"], f"{field}.match_prefix_hex", nonempty=True)))
    if "match_bytes" in raw:
        key = f"{field}.match_bytes"
        items = _list(raw["match_bytes"], key)
        if not items:
            raise ValueError(f"{key} must not be empty")
        for i, item in enumerate(items):
            path = f"{key}[{i}]"
            _mapping(item, path, {"offset", "hex"})
            checks.append((_integer(item.get("offset"), f"{path}.offset"),
                           _hex(item.get("hex"), f"{path}.hex", nonempty=True)))
    return tuple(checks)


def _rule(raw: Dict[str, Any], field: str, framing: Optional[Framing]) -> Rule:
    _mapping(raw, field, _RULE_KEYS)
    if framing is None:
        for key in _FRAMED:
            if key in raw:
                raise ValueError(f"{field}.{key} requires length_prefix")

    checks = _checks(raw, field)
    matches = [key for key in _MATCH if key in raw]
    if checks and matches:
        key = "match_prefix_hex" if "match_prefix_hex" in raw else "match_bytes"
        raise ValueError(f"{field}.{key} conflicts with {matches[0]}")
    if framing and len(matches) > 1:
        raise ValueError(f"{field}.{matches[1]} conflicts with {matches[0]}")
    exact = None
    if "match_text" in raw:
        exact = _string(raw["match_text"], f"{field}.match_text").encode()
    if "match_hex" in raw:
        exact = _hex(raw["match_hex"], f"{field}.match_hex")
    regex = None
    if "match_regex" in raw:
        pattern = _string(raw["match_regex"], f"{field}.match_regex")
        try:
            regex = re.compile(pattern)
        except (re.error, OverflowError, RecursionError, ValueError) as exc:
            raise ValueError(f"{field}.match_regex invalid regex: {exc}") from exc

    replies = [key for key in _REPLY if key in raw]
    empty = _boolean(raw.get("reply_empty_frame", False), f"{field}.reply_empty_frame")
    bare = _boolean(raw.get("raw_reply", False), f"{field}.raw_reply")
    template = ()
    if "reply_template_hex" in raw:
        if replies or "reply_empty_frame" in raw:
            raise ValueError(f"{field}.reply_template_hex conflicts with static or empty reply")
        template = _template(raw["reply_template_hex"], f"{field}.reply_template_hex")
    if empty and (replies or bare):
        raise ValueError(f"{field}.reply_empty_frame conflicts with static or raw reply")
    if framing and len(replies) > 1:
        raise ValueError(f"{field}.{replies[1]} conflicts with {replies[0]}")
    # Validate all legacy fields, retaining the original reply priority.
    reply = b""
    for key in reversed(replies):
        path = f"{field}.{key}"
        if key == "reply_text":
            reply = _string(raw[key], path).encode()
        else:
            reply = _hex(raw[key], path)
            if key == "reply_lrc_hex":
                reply += bytes([compute_lrc(reply)])
        if framing and len(reply) > framing.max_frame_bytes:
            raise ValueError(f"{path} exceeds max_frame_bytes")

    delay = raw.get("delay_ms", 0)
    if type(delay) not in (int, float) or not 0 <= delay <= 2**31 - 1:
        raise ValueError(f"{field}.delay_ms must be a nonnegative finite delay")
    return Rule(
        name=_string(raw.get("name", ""), f"{field}.name"),
        exact=exact, regex=regex, default=_boolean(raw.get("default", False), f"{field}.default"),
        checks=checks, reply=reply, template=template, empty_frame=empty, raw_reply=bare,
        partial_bytes=_integer(raw["partial_bytes"], f"{field}.partial_bytes") if "partial_bytes" in raw else None,
        delay=delay / 1000,
        chunk_bytes=_integer(raw["reply_chunk_bytes"], f"{field}.reply_chunk_bytes", 1)
        if "reply_chunk_bytes" in raw else None,
        chunk_delay=_integer(raw.get("reply_chunk_delay_ms", 0), f"{field}.reply_chunk_delay_ms",
                             0, 2**31 - 1) / 1000,
        disconnect=_boolean(raw.get("disconnect", False), f"{field}.disconnect"),
    )


def _endpoint(raw, field) -> Endpoint:
    _mapping(raw, field, _LIMITS | {"name", "transport", "path", "host", "port", "framing", "rules"})
    name = _string(raw.get("name"), f"{field}.name", nonempty=True)
    transport = raw.get("transport")
    if transport not in ("unix", "tcp"):
        raise ValueError(f"{field}.transport must be unix or tcp")
    path = None
    port = None
    host = _string(raw.get("host", "127.0.0.1"), f"{field}.host", nonempty=True)
    if "\0" in host:
        raise ValueError(f"{field}.host contains NUL")
    if transport == "tcp" or "port" in raw:
        port = _integer(raw.get("port"), f"{field}.port", 0, 65535)
    if transport == "unix" or "path" in raw:
        value = _string(raw.get("path", f"{name}.sock"), f"{field}.path", nonempty=True)
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or not path.name or "\0" in value:
            raise ValueError(f"{field}.path must be a relative socket path inside the runtime directory")
    framing = _framing(raw, field)
    rules = _list(raw.get("rules", []), f"{field}.rules")
    return Endpoint(name, transport, path, host, port, framing, tuple(
        _rule(rule, f"{field}.rules[{i}]", framing) for i, rule in enumerate(rules)
    ))


def parse_mocks_config(data: Any) -> Tuple[Endpoint, ...]:
    _mapping(data, "mocks", {"endpoints"})
    endpoints = _list(data.get("endpoints"), "endpoints")
    return tuple(_endpoint(raw, f"endpoints[{i}]") for i, raw in enumerate(endpoints))


def load_mocks_config(path: Path, runtime: Optional[Path] = None) -> Tuple[Endpoint, ...]:
    if yaml is None:
        raise ValueError("PyYAML is required to load mocks")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Cannot read mocks file {path}: {exc}") from exc
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid YAML in mocks file {path}: {exc}") from exc
    endpoints = parse_mocks_config(data)
    if runtime is not None:
        for i, endpoint in enumerate(endpoints):
            if endpoint.transport == "unix":
                try:
                    (runtime / endpoint.path).resolve().relative_to(runtime.resolve())
                except (ValueError, RuntimeError, OSError) as exc:
                    raise ValueError(f"endpoints[{i}].path is outside the runtime directory or invalid") from exc
    return endpoints
