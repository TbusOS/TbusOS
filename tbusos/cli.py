"""Command-line entry point for TbusOS."""

from __future__ import annotations

import argparse
import json
import math
import os
from contextlib import contextmanager, nullcontext, redirect_stdout
from pathlib import Path
import signal
import sys
from threading import Event
from typing import Optional, Sequence

from .build import build_board
from .clean import clean_board
from .config import (
    discover_boards,
    doctor,
    find_repo_root,
    load_board_config,
    save_default_board,
    select_board_name,
    validate_board_config,
)
from .debug import analyze_perf, analyze_strace, build_ai_brief, generate_gdbinits
from .run import GuestShellSession, PeripheralStubServer, QMPClient, start_vm, stop_vm, vm_status


class _HelpRequested(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self.add_argument("-b", "--board", default=argparse.SUPPRESS, help="select a board")
        self.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                          help="emit a single JSON object")

    def error(self, message):
        raise ValueError(message)

    def print_help(self, file=None):
        raise _HelpRequested(self.format_help())


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def _positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("expected a positive, finite timeout")
    return number


def _json_object(value):
    try:
        parsed = json.loads(value)
        json.dumps(parsed, allow_nan=False)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON object: {exc}") from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("expected a JSON object")
    return parsed


def _make_parser():
    parser = _Parser(prog="tbusos", description="Build, run and debug a TbusOS guest.")
    commands = parser.add_subparsers(dest="command", required=True)

    config = commands.add_parser("config", help="discover and validate boards")
    actions = config.add_subparsers(dest="action", required=True)
    for action in ("list", "show", "validate", "doctor"):
        actions.add_parser(action)
    actions.add_parser("use").add_argument("selected_board", metavar="board")

    build = commands.add_parser("build", help="build board artifacts")
    for target in ("kernel", "modules", "perf", "rootfs", "all"):
        build.add_argument(f"--{target}", action="store_true")
    build.add_argument("-j", "--jobs", type=_positive_int)

    run = commands.add_parser("run", help="control the guest and peripheral stub")
    actions = run.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    mode = start.add_mutually_exclusive_group()
    mode.add_argument("--daemon", dest="background", action="store_true")
    mode.add_argument("--fg", dest="background", action="store_false")
    boot = start.add_mutually_exclusive_group()
    for boot_mode in ("full", "mtd"):
        boot.add_argument(f"--{boot_mode}", dest="boot_mode", action="store_const", const=boot_mode)
    start.set_defaults(background=True, boot_mode="diag")
    for flag in ("gui", "stub", "gdb-wait", "docker"):
        start.add_argument(f"--{flag}", action="store_true")
    for action in ("stop", "status", "stub"):
        actions.add_parser(action)
    shell = actions.add_parser("shell")
    shell.add_argument("cmd", nargs="?")
    shell.add_argument("--timeout", type=_positive_seconds)
    shell.add_argument("--bg", action="store_true")
    shell.add_argument("--ctrl-c", action="store_true")
    qmp = actions.add_parser("qmp")
    qmp.add_argument("cmd")
    qmp.add_argument("--args", type=_json_object)

    debug = commands.add_parser("debug", help="generate GDB scripts and analyze diagnostics")
    actions = debug.add_subparsers(dest="action", required=True)
    actions.add_parser("gdbinit")
    for action in ("strace", "perf"):
        actions.add_parser(action).add_argument("path", type=Path)
    brief = actions.add_parser("brief")
    for source in ("strace", "perf", "console"):
        brief.add_argument(f"--{source}", type=Path)
    brief.add_argument("--max-chars", type=int, default=4000)

    clean = commands.add_parser("clean", help="remove generated board files")
    clean.add_argument("--all", action="store_true")
    clean.add_argument("--dry-run", action="store_true")
    commands.add_parser("mcp", help="serve MCP over stdio")
    return parser


def board_config(action, board=None):
    root = find_repo_root()
    if action == "list":
        boards = [
            {"name": ref.name, "path": str(ref.config_path), "is_local": ref.is_local}
            for ref in discover_boards(root).values()
        ]
        return {"boards": boards, "default": select_board_name(board, root)}
    if action == "use":
        if not board:
            raise ValueError("board is required for use")
        path = save_default_board(root, board)
        return {"board": board, "path": str(path)}
    cfg = load_board_config(board, repo_root=root)
    if action == "show":
        return cfg.to_dict()
    return {"validate": validate_board_config, "doctor": doctor}[action](cfg)


def _run_stub(cfg):
    stub = PeripheralStubServer(cfg)
    stopping = Event()

    def stop(*_):
        stopping.set()

    handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        stub.start()
        print(f"Peripheral stub running for {cfg.name}", file=sys.stderr, flush=True)
        stopping.wait()
    finally:
        try:
            stub.stop()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
    return {"board": cfg.name, "running": False}


def _run(args, cfg):
    if args.action == "start":
        return start_vm(
            cfg, background=args.background, gui=args.gui or cfg.qemu.enable_gui,
            stub=args.stub, gdb_wait=args.gdb_wait, boot_mode=args.boot_mode,
            docker=args.docker,
        )
    if args.action == "stop":
        return stop_vm(cfg)
    if args.action == "status":
        return vm_status(cfg)
    if args.action == "stub":
        return _run_stub(cfg)
    if args.action == "qmp":
        with QMPClient(cfg) as qmp:
            return {"result": qmp.command(args.cmd, args.args)}
    if args.ctrl_c:
        if args.cmd is not None or args.bg:
            raise ValueError("--ctrl-c cannot be combined with a command or --bg")
    elif not args.cmd:
        raise ValueError("run shell requires a command or --ctrl-c")

    shell_options = {} if args.timeout is None else {"timeout": args.timeout}
    shell = GuestShellSession(cfg, **shell_options)
    try:
        if args.ctrl_c:
            shell.reconnect()
            shell.send_ctrl_c()
            return {"board": cfg.name, "sent": True}
        return shell.exec(args.cmd, background=args.bg)
    finally:
        shell.close()


def _execute(args, board):
    if args.command == "config":
        return board_config(args.action, args.selected_board if args.action == "use" else board)
    cfg = load_board_config(board)
    if args.command == "build":
        return build_board(
            cfg, kernel=args.all or args.kernel, perf=args.all or args.perf,
            rootfs=args.all or args.rootfs, jobs=args.jobs, modules=args.modules,
        )
    if args.command == "run":
        return _run(args, cfg)
    if args.command == "clean":
        return clean_board(cfg, all_files=args.all, dry_run=args.dry_run)
    if args.action == "gdbinit":
        return generate_gdbinits(cfg)
    if args.action == "strace":
        return analyze_strace(args.path)
    if args.action == "perf":
        return analyze_perf(args.path, cfg=cfg)
    return build_ai_brief(
        cfg, strace_text=args.strace, perf_text=args.perf, console_log=args.console,
        max_chars=args.max_chars,
    )


@contextmanager
def _logs_to_stderr():
    # Python and inherited subprocess output must both stay off the JSON stream.
    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        with redirect_stdout(sys.stderr):
            yield
    finally:
        os.dup2(saved, 1)
        os.close(saved)


def _result_status(result):
    if result.get("ok") is False:
        return {"error": "Operation reported errors", **result}
    if result.get("exit_code", 0):
        return {"ok": False, "error": f"Command exited with code {result['exit_code']}", **result}
    return {"ok": True, **result}


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Recognize JSON mode even when parsing fails before argparse reaches the flag.
    json_mode = "--json" in (argv[:argv.index("--")] if "--" in argv else argv)
    try:
        args = _make_parser().parse_args(argv)
        board = getattr(args, "board", None)
        if args.command == "mcp":
            from .mcp import serve_stdio

            serve_stdio(board=board)
            return 0
        with _logs_to_stderr() if json_mode else nullcontext():
            result = _result_status(_execute(args, board))
        output = json.dumps(result, allow_nan=False, indent=None if json_mode else 2)
    except _HelpRequested as exc:
        output = json.dumps({"ok": True, "help": str(exc)}) if json_mode else str(exc).rstrip()
        print(output)
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        error = str(exc) or type(exc).__name__
        if json_mode:
            print(json.dumps({"ok": False, "error": error}))
        else:
            print(f"tbusos: {error}", file=sys.stderr)
        return 1
    print(output)
    return 0 if result["ok"] else 1
