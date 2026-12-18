"""Persistent TbusOS tools over stdio JSON-RPC."""

from __future__ import annotations

import json
import math
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
import sys
from typing import Dict

from . import __version__
from .cli import _result_status, board_config
from .config import load_board_config
from .debug import GdbMiSession, analyze_perf, analyze_strace, build_ai_brief, generate_gdbinits
from .run import GuestShellSession, PeripheralStubServer, QMPClient, start_vm, stop_vm, vm_status


PROTOCOL_VERSION = "2024-11-05"

_STRING = {"type": "string"}
_BOOLEAN = {"type": "boolean"}
_NONNEGATIVE = {"type": "integer", "minimum": 0}


def _tool(name, description, actions, properties=None, required_by_action=None):
    schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": actions.split()},
            "board": {"type": "string", "description": "Board name, otherwise use the default"},
            **(properties or {}),
        },
        "required": ["action"],
        "additionalProperties": False,
    }
    if required_by_action:
        schema["allOf"] = [
            {"if": {"properties": {"action": {"const": action}}}, "then": requirements}
            for action, requirements in required_by_action.items()
        ]
    return {"name": name, "description": description, "inputSchema": schema}


_TOOLS = [
    _tool(
        "vm_control", "Start, stop, reset or inspect a VM and manage its peripheral stub.",
        "start stop status reset stub_start stub_stop",
        {
            "gui": _BOOLEAN, "stub": _BOOLEAN, "gdb_wait": _BOOLEAN, "docker": _BOOLEAN,
            "boot_mode": {"type": "string", "enum": ["diag", "full", "mtd"]},
        },
    ),
    _tool(
        "guest_shell", "Run shell commands, interrupt the shell or read serial output.",
        "exec ctrl_c console_tail reconnect",
        {
            "command": _STRING, "timeout": {"type": "number", "exclusiveMinimum": 0},
            "background": _BOOLEAN, "lines": _NONNEGATIVE,
        },
        {"exec": {"required": ["command"]}},
    ),
    _tool(
        "guest_gdb", "Debug a guest using a persistent GDB/MI process.",
        "connect command breakpoint backtrace registers continue interrupt eval generate_gdbinit close",
        {
            "host": _STRING, "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "extended": _BOOLEAN, "binary": {"type": "string", "description": "Local ELF for symbols"},
            "location": _STRING, "expr": _STRING, "mi_command": _STRING,
            "max_frames": {"type": "integer", "minimum": 1},
        },
        {
            "command": {"required": ["mi_command"]},
            "breakpoint": {"required": ["location"]},
            "eval": {"required": ["expr"]},
        },
    ),
    _tool(
        "vm_ui", "Capture a screenshot, send virtual keyboard or tablet input, or query QMP status.",
        "screendump send_key pointer_event status",
        {
            "output_path": _STRING,
            "keys": {"type": "array", "items": _STRING, "minItems": 1},
            "x": {"type": "integer", "minimum": 0, "maximum": 32767},
            "y": {"type": "integer", "minimum": 0, "maximum": 32767},
            "button": _STRING, "pressed": _BOOLEAN,
        },
        {"send_key": {"required": ["keys"]}, "pointer_event": {"required": ["x", "y"]}},
    ),
    _tool(
        "debug_analyze", "Analyze strace or perf output, or combine diagnostic evidence into a brief.",
        "strace perf brief",
        {
            "strace_path": _STRING, "strace_text": _STRING,
            "perf_path": _STRING, "perf_text": _STRING, "console_path": _STRING,
            "gdb_bt": {"type": ["string", "object"]}, "max_chars": _NONNEGATIVE,
        },
        {
            source: {"anyOf": [{"required": [source + "_path"]}, {"required": [source + "_text"]}]}
            for source in ("strace", "perf")
        },
    ),
    _tool(
        "board_config", "List, show or validate boards, diagnose host setup, or set the default board.",
        "list show validate doctor use", required_by_action={"use": {"required": ["board"]}},
    ),
]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in _TOOLS}


def _check_value(key, value, schema):
    types = schema["type"]
    types = [types] if isinstance(types, str) else types
    json_types = {"string": (str,), "boolean": (bool,), "object": (dict,),
                  "array": (list,), "number": (int, float), "integer": (int,)}
    if not any(type(value) in json_types[kind] for kind in types):
        raise ValueError(f"{key} must be of type {' or '.join(types)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"Invalid {key}: {value!r}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{key} must be finite")
    for bound, invalid in (("minimum", lambda v, b: v < b),
                           ("maximum", lambda v, b: v > b),
                           ("exclusiveMinimum", lambda v, b: v <= b)):
        if bound in schema and invalid(value, schema[bound]):
            raise ValueError(f"{key} violates {bound} {schema[bound]}")
    if "items" in schema:
        if len(value) < schema.get("minItems", 0):
            raise ValueError(f"{key} must not be empty")
        for item in value:
            _check_value(key, item, schema["items"])


def _check_arguments(name, args):
    if name not in _SCHEMAS:
        raise ValueError(f"Unknown tool: {name!r}")
    schema = _SCHEMAS[name]
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be an object")
    if "action" not in args:
        raise ValueError("action is required")
    for key, value in args.items():
        if key not in schema["properties"]:
            raise ValueError(f"Unknown argument: {key}")
        _check_value(key, value, schema["properties"][key])
    for rule in schema.get("allOf", ()):
        if rule["if"]["properties"]["action"]["const"] != args["action"]:
            continue
        requirements = rule["then"]
        for key in requirements.get("required", ()):
            if key not in args:
                raise ValueError(f"{key} is required for {args['action']}")
        choices = requirements.get("anyOf")
        if choices and not any(all(key in args for key in choice["required"]) for choice in choices):
            raise ValueError(f"A path or inline text is required for {args['action']}")


class _FramingError(ValueError):
    pass


def _bad_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


class TbusOSMcpServer:
    def __init__(self, stdin=None, stdout=None, *, board=None):
        source = sys.stdin if stdin is None else stdin
        sink = sys.stdout if stdout is None else stdout
        self._stdin = getattr(source, "buffer", source)
        self._stdout = getattr(sink, "buffer", sink)
        self._framing = None
        self._board = board
        self._shutdown = False
        self._shells: Dict[str, GuestShellSession] = {}
        self._gdbs: Dict[str, GdbMiSession] = {}
        self._qmps: Dict[str, QMPClient] = {}
        self._stubs: Dict[str, PeripheralStubServer] = {}

    def list_tools(self):
        return deepcopy(_TOOLS)

    def call_tool(self, name, arguments=None):
        try:
            if self._shutdown:
                raise RuntimeError("MCP server has shut down")
            args = {} if arguments is None else arguments
            _check_arguments(name, args)
            tool = {
                "vm_control": self._vm_control, "guest_shell": self._guest_shell,
                "guest_gdb": self._guest_gdb, "vm_ui": self._vm_ui,
                "debug_analyze": self._debug_analyze,
            }
            action = args["action"]
            board = args.get("board") or self._board
            if name == "board_config":
                result = board_config(action, args.get("board") if action == "use" else board)
            else:
                result = tool[name](load_board_config(board), action, args)
            if result.get("status") == "error":
                result = {
                    **result, "ok": False,
                    "error": result.get("payload", {}).get("msg", "Command failed"),
                }
            result = _result_status(result)
            text = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception as exc:
            result = {"ok": False, "error": str(exc) or type(exc).__name__}
            text = json.dumps(result, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}], "isError": not result["ok"]}

    @staticmethod
    def _close_session(pool, board, method="close"):
        session = pool.pop(board, None)
        if session is not None:
            getattr(session, method)()

    def _close_guest_sessions(self, board):
        for pool in (self._shells, self._gdbs):
            self._close_session(pool, board)

    def _qmp(self, cfg):
        if cfg.name not in self._qmps:
            self._qmps[cfg.name] = QMPClient(cfg)
        return self._qmps[cfg.name]

    def _start_stub(self, cfg):
        if cfg.name in self._stubs:
            return False
        stub = PeripheralStubServer(cfg)
        stub.start()
        self._stubs[cfg.name] = stub
        return True

    def _vm_control(self, cfg, action, args):
        board = cfg.name
        if action == "start":
            started_stub = args.get("stub", False) and self._start_stub(cfg)
            try:
                status = start_vm(
                    cfg, background=True, gui=args.get("gui", cfg.qemu.enable_gui),
                    gdb_wait=args.get("gdb_wait", False), boot_mode=args.get("boot_mode", "diag"),
                    docker=args.get("docker", False),
                )
            except BaseException:
                if started_stub:
                    self._close_session(self._stubs, board, "stop")
                raise
            return {**status, "stub_running": board in self._stubs}
        if action == "stop":
            self._close_guest_sessions(board)
            self._close_session(self._qmps, board)
            try:
                return stop_vm(cfg)
            finally:
                self._close_session(self._stubs, board, "stop")
        if action == "reset":
            result = self._qmp(cfg).command("system_reset")
            self._close_guest_sessions(board)
            return {"board": board, "result": result}
        if action == "stub_start":
            self._start_stub(cfg)
        if action == "stub_stop":
            self._close_session(self._stubs, board, "stop")
        status = vm_status(cfg)
        status["stub_running"] = board in self._stubs or status.get("stub_pid") is not None
        return status

    def _guest_shell(self, cfg, action, args):
        board = cfg.name
        shell = self._shells.get(board)
        if action == "console_tail":
            if shell is None:
                shell = GuestShellSession(cfg)
            return {"output": shell.read_console_tail(args.get("lines", 80))}
        first_call = shell is None
        if first_call:
            shell = self._shells[board] = GuestShellSession(cfg)
        try:
            if action == "exec":
                return shell.exec(args["command"], timeout=args.get("timeout"),
                                  background=args.get("background", False))
            if action == "ctrl_c":
                if first_call:
                    shell.reconnect()
                shell.send_ctrl_c()
                return {"sent": True}
            shell.reconnect()
            return {"connected": True}
        except OSError:
            self._close_session(self._shells, board)
            raise

    def _guest_gdb(self, cfg, action, args):
        board = cfg.name
        if action == "generate_gdbinit":
            return generate_gdbinits(cfg)
        if action == "close":
            self._close_session(self._gdbs, board)
            return {"closed": True}
        if board not in self._gdbs:
            self._gdbs[board] = GdbMiSession(cfg=cfg)
        gdb = self._gdbs[board]
        if action == "connect":
            symbols = gdb.load_symbols(args.get("binary"), str(cfg.paths.rootfs_staging_dir))
            if symbols.get("status") == "error":
                return symbols
            return gdb.connect(args.get("host", "127.0.0.1"), args.get("port", cfg.qemu.ports.gdb),
                               extended=args.get("extended", True))
        return {
            "command": lambda: gdb.raw_mi(args["mi_command"]),
            "breakpoint": lambda: gdb.set_breakpoint(args["location"]),
            "backtrace": lambda: gdb.backtrace(args.get("max_frames", 32)),
            "registers": lambda: gdb.registers(),
            "continue": lambda: gdb.continue_exec(),
            "interrupt": lambda: gdb.interrupt(),
            "eval": lambda: gdb.eval_expr(args["expr"]),
        }[action]()

    def _vm_ui(self, cfg, action, args):
        qmp = self._qmp(cfg)
        if action == "screendump":
            return {"output_path": str(qmp.screendump(args.get("output_path")))}
        if action == "send_key":
            return {"result": qmp.send_key(args["keys"])}
        if action == "pointer_event":
            return {"result": qmp.pointer_event(args["x"], args["y"], args.get("button", "left"),
                                                args.get("pressed", True))}
        return qmp.query_status()

    @staticmethod
    def _debug_analyze(cfg, action, args):
        def source(kind):
            if kind + "_path" in args:
                return Path(args[kind + "_path"])
            if kind + "_text" in args:
                # The analyzers also accept string filenames. Mark inline input as text.
                return args[kind + "_text"] + "\n"
            return None

        if action == "strace":
            return analyze_strace(source("strace"))
        if action == "perf":
            return analyze_perf(source("perf"), cfg=cfg)
        console = Path(args["console_path"]) if "console_path" in args else None
        return build_ai_brief(
            cfg, strace_text=source("strace"), perf_text=source("perf"),
            console_log=console, gdb_bt=args.get("gdb_bt"), max_chars=args.get("max_chars", 4000),
        )

    def shutdown(self):
        self._shutdown = True
        for pool, method in ((self._shells, "close"), (self._gdbs, "close"),
                             (self._qmps, "close"), (self._stubs, "stop")):
            for board in list(pool):
                with suppress(Exception):
                    self._close_session(pool, board, method)

    @staticmethod
    def _error(request_id, code, message):
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def _handle_request(self, request):
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or type(request.get("id")) not in (type(None), str, int, float)):
            return self._error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        if isinstance(request_id, float) and not math.isfinite(request_id):
            return self._error(None, -32600, "Invalid Request")
        method = request["method"]
        notification = "id" not in request
        params = request.get("params", {})
        if not isinstance(params, dict):
            return None if notification else self._error(request_id, -32602, "Expected an object for params")
        if method in ("exit", "shutdown"):
            self.shutdown()
        if notification:
            return None

        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                "serverInfo": {"name": "tbusos", "version": __version__},
            }
        elif method in ("ping", "shutdown", "exit"):
            result = {}
        elif method == "tools/list":
            result = {"tools": self.list_tools()}
        elif method == "tools/call":
            if not isinstance(params.get("name"), str):
                return self._error(request_id, -32602, "Expected a tool name")
            result = self.call_tool(params["name"], params.get("arguments", {}))
        else:
            return self._error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _bytes(chunk):
        return chunk.encode("utf-8") if isinstance(chunk, str) else chunk

    def _read_frame(self):
        first = self._bytes(self._stdin.readline())
        while first and not first.strip():
            first = self._bytes(self._stdin.readline())
        if not first:
            return None
        framed = first.lower().startswith((b"content-length:", b"content-type:"))
        if self._framing is None:
            self._framing = "length" if framed else "line"
        if not framed:
            return first

        length = None
        line = first
        while line.strip():
            key, separator, value = line.partition(b":")
            if not separator:
                raise _FramingError("Invalid frame header")
            if key.lower() == b"content-length":
                if length is not None or not value.strip().isdigit():
                    raise _FramingError("Invalid Content-Length")
                try:
                    length = int(value.strip())
                except ValueError as exc:
                    raise _FramingError("Invalid Content-Length") from exc
            line = self._bytes(self._stdin.readline())
            if not line:
                raise _FramingError("Incomplete frame header")
        if length is None:
            raise _FramingError("Missing Content-Length")

        body = bytearray()
        # A text stream counts characters, while Content-Length always counts bytes.
        binary = isinstance(self._stdin.read(0), bytes)
        while len(body) < length:
            size = min(length - len(body), 65536) if binary else 1
            chunk = self._bytes(self._stdin.read(size))
            if not chunk or len(body) + len(chunk) > length:
                raise _FramingError("Invalid frame body length")
            body.extend(chunk)
        return bytes(body)

    def _write(self, response):
        body = json.dumps(response, allow_nan=False).encode("utf-8")
        if self._framing == "length":
            wire = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        else:
            wire = body + b"\n"
        try:
            self._stdout.write(wire)
        except TypeError:
            self._stdout.write(wire.decode("utf-8"))
        self._stdout.flush()

    def _dispatch(self, frame):
        try:
            request = json.loads(frame.decode("utf-8"), parse_constant=_bad_constant)
        except (ValueError, RecursionError):
            return self._error(None, -32700, "Parse error")
        if isinstance(request, list) and request:
            replies = []
            for item in request:
                reply = self._handle_request(item)
                if reply is not None:
                    replies.append(reply)
                if self._shutdown:
                    break
            return replies or None
        return self._handle_request(request)

    def serve(self):
        try:
            while not self._shutdown:
                try:
                    frame = self._read_frame()
                except _FramingError as exc:
                    self._write(self._error(None, -32700, str(exc)))
                    break
                if frame is None:
                    break
                reply = self._dispatch(frame)
                if reply is not None:
                    self._write(reply)
        except (BrokenPipeError, KeyboardInterrupt):
            pass
        finally:
            self.shutdown()


def serve_stdio(stdin=None, stdout=None, *, board=None):
    TbusOSMcpServer(stdin, stdout, board=board).serve()
