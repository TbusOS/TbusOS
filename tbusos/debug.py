"""Debugging helpers for board artifacts and persistent GDB/MI sessions."""

from __future__ import annotations

import ast
from collections import Counter, deque
import json
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
from typing import Any, Dict, List, Optional, Tuple, Union

from .config import BoardConfig, find_repo_root, load_board_config


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def generate_gdbinits(cfg: BoardConfig) -> Dict[str, str]:
    paths = cfg.paths
    directory = paths.out_debug_dir.absolute()
    directory.mkdir(parents=True, exist_ok=True)
    staging = paths.rootfs_staging_dir.absolute()
    libraries = ":".join(str(staging / subdir) for subdir in ("base/lib", "lib", "usr/lib"))
    arch = {"armv7": "arm", "arm64": "aarch64"}.get(cfg.arch, cfg.arch)
    common = f"set architecture {arch}\nset pagination off\n"

    user = directory / "gdbinit.user"
    user.write_text(
        common
        + f"set sysroot {staging}\n"
        + f"set solib-search-path {libraries}\n"
        + f"target extended-remote 127.0.0.1:{cfg.qemu.ports.gdb}\n",
        encoding="utf-8",
    )
    kernel = directory / "gdbinit.kernel"
    vmlinux = str((paths.out_kernel_dir / "vmlinux").absolute())
    kernel.write_text(
        common
        + f"add-auto-load-safe-path {paths.kernel_build_dir.absolute()}\n"
        + f"file {_quote(vmlinux) if any(c.isspace() for c in vmlinux) else vmlinux}\n"
        + "target remote 127.0.0.1:1234\n",
        encoding="utf-8",
    )
    return {"user": str(user), "kernel": str(kernel)}


_C_STRING = r'"(?:\\.|[^"\\])*"'
_MI_RECORD = re.compile(r"^(?P<token>\d*)(?P<kind>[\^*])(?P<status>[\w-]+)(?:,(?P<body>.*))?$")
_MI_PART = re.compile(rf'{_C_STRING}|[\w-]+=|[{{}}\[\],]|[^,}}\]]+')


def _unquote(value: str) -> str:
    try:
        return ast.literal_eval(value)
    except (SyntaxError, ValueError):
        return value[1:-1]


def _mi_payload(body: str) -> Dict[str, Any]:
    """Decode MI tuples, value lists and result lists (which can repeat keys)."""
    parts = iter(_MI_PART.findall("{" + body + "}"))
    current = next(parts)

    def parse_value() -> Any:
        nonlocal current
        part = current
        current = next(parts, "")
        if part in ("{", "["):
            end = "}" if part == "{" else "]"
            entries = []
            while current != end:
                if not current:
                    raise ValueError("unterminated MI value")
                entries.append(parse_value())
                if current == ",":
                    current = next(parts, "")
                elif current != end:
                    raise ValueError("invalid MI value separator")
            current = next(parts, "")
            if part == "{":
                return {key: value for entry in entries for key, value in entry.items()}
            return entries
        if part.endswith("="):
            return {part[:-1]: parse_value()}
        return _unquote(part) if part.startswith('"') else part

    try:
        return parse_value()
    except (ValueError, AttributeError, RecursionError):
        return {"raw": body}


class GdbMiSession:
    """Keep one GDB process and serialize commands while continuously reading MI.

    Command responses expose their result status, decoded payload, and any buffered
    console output and execution events. Events arriving between commands are
    returned by the next command.
    """

    def __init__(
        self,
        gdb_binary: Optional[str] = None,
        cwd: Optional[Union[str, Path]] = None,
        *,
        cfg: Optional[BoardConfig] = None,
    ):
        if gdb_binary is None and cfg is None:
            try:
                root = find_repo_root(Path(cwd) if cwd is not None else Path(__file__).parent)
                cfg = load_board_config(repo_root=root)
            except FileNotFoundError:
                pass
        self.gdb_binary = gdb_binary
        self.cwd = cwd
        self._cross_gdb = f"{cfg.cross_compile}gdb" if cfg and cfg.cross_compile else None
        self._process: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._lifecycle = threading.Lock()
        self._command_lock = threading.Lock()
        self._condition = threading.Condition()
        self._token = 0
        self._waiting_token: Optional[int] = None
        self._response: Optional[Dict[str, Any]] = None
        self._eof = False
        self._console = deque(maxlen=1024)
        self._events = deque(maxlen=256)

    def start(self) -> None:
        with self._lifecycle:
            if self.is_alive():
                return
            if self._process is not None:
                self._dispose()
            binary = self.gdb_binary
            if binary is None:
                for candidate in (self._cross_gdb, "gdb-multiarch", "gdb"):
                    if candidate and shutil.which(candidate):
                        binary = candidate
                        break
            if binary is None:
                raise FileNotFoundError("No GDB executable found")
            process = subprocess.Popen(
                [binary, "--interpreter=mi2", "-nx", "-q"],
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with self._condition:
                self._process = process
                self._eof = False
                self._console.clear()
                self._events.clear()
            self._reader = threading.Thread(target=self._read, args=(process,), daemon=True)
            self._reader.start()

    def _read(self, process: subprocess.Popen) -> None:
        try:
            for line in process.stdout:
                line = line.rstrip("\r\n")
                record = _MI_RECORD.match(line)
                with self._condition:
                    if self._process is not process:
                        return
                    if record:
                        token = int(record["token"]) if record["token"] else None
                        response = {
                            "token": token,
                            "status": record["status"],
                            "payload": _mi_payload(record["body"] or ""),
                            "raw": line,
                        }
                        if record["kind"] == "*":
                            self._events.append(response)
                        elif token is not None and token == self._waiting_token:
                            self._response = response
                            self._condition.notify_all()
                    elif line.startswith('~"'):
                        self._console.append(_unquote(line[1:]))
        finally:
            process.stdout.close()
            with self._condition:
                if self._process is process:
                    self._eof = True
                    self._condition.notify_all()

    def raw_mi(self, cmd: str, timeout: float = 15.0) -> Dict[str, Any]:
        if not cmd.startswith("-") or any(c in cmd for c in "\r\n"):
            raise ValueError("Expected one GDB/MI command starting with '-'")
        with self._command_lock:
            self.start()
            with self._condition:
                process = self._process
                if process is None:
                    raise RuntimeError("GDB session closed before command was sent")
                self._token += 1
                self._waiting_token = self._token
                self._response = None
                try:
                    process.stdin.write(f"{self._token}{cmd}\n")
                    process.stdin.flush()
                    ready = self._condition.wait_for(
                        lambda: self._response is not None or self._eof or self._process is not process,
                        timeout=timeout,
                    )
                    if not ready:
                        raise TimeoutError(f"GDB did not answer {cmd.split()[0]}")
                    response = self._response
                    if response is None:
                        raise RuntimeError("GDB session ended before responding")
                    response["console"] = list(self._console)
                    response["events"] = list(self._events)
                    self._console.clear()
                    self._events.clear()
                    return response
                finally:
                    self._waiting_token = None
                    self._response = None

    def connect(self, host: str = "127.0.0.1", port: int = 2345, extended: bool = True) -> Dict[str, Any]:
        protocol = "extended-remote" if extended else "remote"
        if not re.fullmatch(r"[\w.:%\[\]-]+", host):
            raise ValueError("Invalid GDB remote hostname or address")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return self.raw_mi(f"-target-select {protocol} {host}:{int(port)}")

    def load_symbols(self, binary: Optional[str] = None, sysroot: Optional[str] = None) -> Dict[str, Any]:
        result = {}
        if sysroot is not None:
            result = self.raw_mi(f"-interpreter-exec console {_quote(f'set sysroot {sysroot}')}")
            if result["status"] == "error":
                return result
        if binary is not None:
            result = self.raw_mi(f"-file-exec-and-symbols {_quote(str(binary))}")
        return result

    def set_breakpoint(self, location: str) -> Dict[str, Any]:
        return self.raw_mi(f"-break-insert -- {_quote(location)}")

    def continue_exec(self) -> Dict[str, Any]:
        return self.raw_mi("-exec-continue")

    def interrupt(self) -> Dict[str, Any]:
        with self._lifecycle:
            process = self._process
            if process is None or process.poll() is not None:
                raise RuntimeError("GDB session is not running")
            process.send_signal(signal.SIGINT)
        return {"status": "sent"}

    def backtrace(self, max_frames: int = 32) -> Dict[str, Any]:
        if max_frames < 1:
            raise ValueError("max_frames must be positive")
        return self.raw_mi(f"-stack-list-frames 0 {max_frames - 1}")

    def registers(self) -> Dict[str, Any]:
        return self.raw_mi("-data-list-register-values x")

    def eval_expr(self, expr: str) -> Dict[str, Any]:
        return self.raw_mi(f"-data-evaluate-expression {_quote(expr)}")

    def is_alive(self) -> bool:
        process = self._process
        return process is not None and process.poll() is None

    def _dispose(self) -> None:
        process = self._process
        reader = self._reader
        with self._condition:
            self._process = None
            self._reader = None
            self._condition.notify_all()
            if process.poll() is None:
                try:
                    process.stdin.write("-gdb-exit\n")
                    process.stdin.flush()
                except OSError:
                    pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        reader.join(timeout=1)
        process.stdin.close()

    def close(self) -> None:
        with self._lifecycle:
            if self._process is not None:
                self._dispose()


def _read_text(source: Union[str, Path]) -> str:
    if isinstance(source, Path):
        return source.read_text(encoding="utf-8", errors="replace")
    if source and "\n" not in source and "\r" not in source:
        candidate = Path(source)
        try:
            is_file = candidate.is_file()
        except (OSError, ValueError):
            is_file = False
        if is_file:
            return candidate.read_text(encoding="utf-8", errors="replace")
    return source


_STRACE_PREFIX = re.compile(
    r"^\s*(?:\[pid\s+(?P<bracket_pid>\d+)\]\s*|(?P<pid>\d+)\s+)?"
    r"(?:(?:\d{2}:\d{2}:\d{2}(?:\.\d+)?|\d+\.\d+)\s+)?"
)
_FD_PATH = r"<(?P<fd_path>[^<>]*)(?:<[^<>]*>[^<>]*)*>"
_STRACE_CALL = re.compile(
    r"^(?P<name>\w+)\((?P<args>.*)\)\s+=\s+(?P<ret>-?\d+|\?)"
    rf"(?:{_FD_PATH})?(?:\s+(?P<errno>E[A-Z0-9]+)\b)?(?:\s.*)?$"
)
_RESUMED = re.compile(r"^<\.\.\.\s+(\w+)\s+resumed>(.*)$")
_STRACE_SIGNAL = re.compile(r"^(?:---\s+(SIG\w+)\b|\+\+\+ killed by (SIG\w+)\b)")
_FATAL_SIGNALS = {
    "SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGINT", "SIGKILL", "SIGPIPE",
    "SIGQUIT", "SIGSEGV", "SIGSYS", "SIGTERM", "SIGTRAP", "SIGXCPU", "SIGXFSZ",
}
_PATH_ARGUMENTS = {
    "access": 0, "open": 0, "stat": 0, "stat64": 0, "lstat": 0, "lstat64": 0,
    "openat": 1, "openat2": 1, "newfstatat": 1, "fstatat64": 1, "statx": 1,
    "faccessat": 1, "faccessat2": 1,
}
_FD_ARG = re.compile(rf"(?P<fd>-?\d+)(?:{_FD_PATH})?")
_STRACE_PATH = re.compile(rf"\s*({_C_STRING})")
_STRACE_AT_PATH = re.compile(rf"\s*[^,<]+(?:{_FD_PATH})?,\s*(?P<path>{_C_STRING})")
_SO_PATH = re.compile(r"\.so(?:\.[^/]*)?$")


def analyze_strace(source: Union[str, Path]) -> Dict[str, Any]:
    """Reassemble syscalls per PID and report device, library and crash evidence."""
    pending_by_pid: Dict[str, Tuple[str, str]] = {}
    fd_table_by_pid: Dict[str, Dict[int, str]] = {}
    missing_devices: Dict[str, None] = {}
    missing_libraries: Dict[str, None] = {}
    failed_ioctls = {}
    permission_denied = {}
    signals = {}

    for line in _read_text(source).splitlines():
        prefix = _STRACE_PREFIX.match(line)
        pid = prefix["bracket_pid"] or prefix["pid"] or ""
        line = line[prefix.end():].strip()

        resumed = _RESUMED.match(line)
        if resumed:
            pending = pending_by_pid.pop(pid, None)
            if pending is None or resumed[1] != pending[0]:
                continue
            line = pending[1] + resumed[2]
        elif line.endswith("<unfinished ...>"):
            name, separator, _ = line.partition("(")
            if separator:
                pending_by_pid[pid] = (name, line[:-len("<unfinished ...>")])
            continue

        event = _STRACE_SIGNAL.match(line)
        if event:
            signum = event[1] or event[2]
            if signum in _FATAL_SIGNALS or event[2]:
                entry = signals.setdefault(
                    (pid, signum), {"pid": pid, "signal": signum, "detail": line},
                )
                if event[2] and entry["detail"] != line:
                    entry["outcome"] = line
            if event[2]:
                pending_by_pid.pop(pid, None)
                fd_table_by_pid.pop(pid, None)
            continue
        if line.startswith("+++ exited "):
            pending_by_pid.pop(pid, None)
            fd_table_by_pid.pop(pid, None)
            continue

        call = _STRACE_CALL.match(line)
        if not call:
            continue
        name, args, returned, errno = call["name"], call["args"], call["ret"], call["errno"]
        path = None
        path_index = _PATH_ARGUMENTS.get(name)
        if path_index == 0:
            quoted = _STRACE_PATH.match(args)
            path = _unquote(quoted[1]) if quoted else None
        elif path_index == 1:
            quoted = _STRACE_AT_PATH.match(args)
            path = _unquote(quoted["path"]) if quoted else None
        fd_table = fd_table_by_pid.setdefault(pid, {})
        if name in ("open", "openat", "openat2") and returned.isdigit():
            opened_path = call["fd_path"] or path
            if opened_path:
                fd_table[int(returned)] = opened_path
            else:
                fd_table.pop(int(returned), None)

        fd_arg = _FD_ARG.match(args)
        if name in ("close", "ioctl") and fd_arg:
            fd = int(fd_arg["fd"])
            path = fd_arg["fd_path"] or fd_table.get(fd)
            if name == "close" and returned == "0":
                fd_table.pop(fd, None)
            if name == "ioctl" and returned == "-1" and errno:
                request_args = args[fd_arg.end():].partition(",")[2].lstrip()
                request_match = re.match(r"_IOC\([^)]*\)|[^,]+", request_args)
                request = request_match[0].strip() if request_match else ""
                failed_ioctls[pid, fd, path, request, errno] = {
                    "pid": pid, "fd": fd, "path": path, "request": request, "errno": errno,
                }
        if path and path.startswith("/dev/") and errno in ("ENOENT", "ENXIO", "ENODEV") and name in _PATH_ARGUMENTS:
            missing_devices[path] = None
        if path and errno == "ENOENT" and _SO_PATH.search(path):
            missing_libraries[path] = None
        if errno in ("EACCES", "EPERM"):
            permission_denied[pid, name, args, errno] = {
                "pid": pid, "syscall": name, "path": path, "errno": errno, "args": args,
            }

    result = {
        "missing_devices": list(missing_devices),
        "missing_libraries": list(missing_libraries),
        "failed_ioctls": list(failed_ioctls.values()),
        "permission_denied": list(permission_denied.values()),
        "signals": list(signals.values()),
    }
    advice = {
        "missing_devices": "Check device nodes, driver registration and board configuration.",
        "missing_libraries": "Check the guest loader search path and shared libraries in the root filesystem.",
        "failed_ioctls": "Compare the failing ioctl requests with the device driver's supported ABI.",
        "permission_denied": "Check filesystem permissions, process credentials and capabilities.",
        "signals": "Use the fault details and a GDB backtrace to locate the crashing code.",
    }
    return {
        **result,
        "summary": {key: len(value) for key, value in result.items()},
        "hints": [advice[key] for key, value in result.items() if value],
    }


_PERF_SAMPLES = re.compile(r"^#\s+Samples:\s*(\d[\d,]*(?:\.\d+)?[KMG]?)", re.I)
_SAMPLE_COUNT = re.compile(r"^[\d,]+(?:\.\d+)?[KMG]?$", re.I)
_PERCENT = re.compile(r"^(\d+(?:\.\d+)?)%\s+")
_PERF_SCRIPT = re.compile(
    r"^\s*(?P<command>.+?)\s+\d+(?:/\d+)?\s+(?:\[\d+\]\s+)?"
    r"\d+(?:\.\d+)?:\s+(?:\d+\s+)?[^ ]+:\s*(?P<frame>.*)$"
)
_PERF_FRAME = re.compile(
    r"^\s*(?P<ip>(?:0x)?[0-9a-fA-F]+)(?:\s+(?P<symbol>.*?))?\s+\((?P<dso>.+)\)\s*$"
)
_RAW_ADDRESS = re.compile(r"^0x[0-9a-fA-F]+$")
_SYMBOL_MODE = re.compile(r"^\[[.kgHuG]\]\s*")
_PerfKey = Tuple[str, str, str]


def _sample_count(value: str) -> int:
    value = value.replace(",", "").upper()
    scale = {"K": 1000, "M": 1000000, "G": 1000000000}.get(value[-1])
    return int(float(value[:-1]) * scale) if scale else int(float(value))


def _perf_report_row(line: str, count_columns: List[str]) -> Optional[Tuple[_PerfKey, float, int]]:
    percentages = []
    while True:
        percent = _PERCENT.match(line)
        if not percent:
            break
        percentages.append(float(percent[1]))
        line = line[percent.end():]
    if not percentages:
        return None

    samples = 0
    for column in count_columns:
        items = line.split(maxsplit=1)
        if not items or not _SAMPLE_COUNT.fullmatch(items[0]):
            break
        if column == "samples":
            samples = _sample_count(items[0])
        line = items[1] if len(items) == 2 else ""

    leading = line.split(maxsplit=1)
    if not count_columns and len(leading) == 2 and _SAMPLE_COUNT.fullmatch(leading[0]):
        if len(leading[1].split()) >= 3:
            samples = _sample_count(leading[0])
            line = leading[1]
    columns = re.split(r"\s{2,}|\t+", line, maxsplit=2)
    if len(columns) != 3:
        columns = line.split(maxsplit=2)
    if len(columns) != 3:
        return None
    command, dso, symbol = columns
    return (command, dso, _SYMBOL_MODE.sub("", symbol)), percentages[-1], samples


def _perf_script_key(command: str, frame: str) -> Optional[_PerfKey]:
    match = _PERF_FRAME.match(frame)
    if not match:
        return None
    symbol = match["symbol"]
    if symbol in (None, "", "[unknown]", "??"):
        symbol = "0x" + re.sub(r"^0x", "", match["ip"])
    return command, match["dso"], symbol


def _perf_elf(cfg: BoardConfig, dso: str) -> Optional[Path]:
    if dso in ("[kernel.kallsyms]", "[kernel]", "vmlinux"):
        elf = cfg.paths.out_kernel_dir / "vmlinux"
        return elf if elf.is_file() else None
    staging = cfg.paths.rootfs_staging_dir.resolve()
    guest_path = Path(re.sub(r" \(deleted\)$", "", dso).lstrip("/"))
    if not guest_path.name:
        return None
    for subdir in ("", "base", "base/lib", "lib", "usr/lib", "bin", "usr/bin"):
        try:
            candidate = (staging / subdir / guest_path).resolve()
            if staging in candidate.parents and candidate.is_file():
                return candidate
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def _symbolize(tool: str, elf: Path, address: str) -> str:
    try:
        output = subprocess.run(
            [tool, "-e", str(elf), "-f", "-C", address],
            capture_output=True, text=True, errors="replace", check=True, timeout=2,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return address
    return output[0] if output and output[0] not in ("", "??") else address


def analyze_perf(
    source: Union[str, Path], cfg: Optional[BoardConfig] = None, top_n: int = 15,
) -> Dict[str, Any]:
    """Summarize perf report self-overhead or perf script leaf-sample frequency."""
    report: Counter = Counter()
    script: Counter = Counter()
    count_columns = []
    reported_total = 0
    report_samples = 0
    script_samples = 0
    pending_command = None

    for line in _read_text(source).splitlines():
        stripped = line.strip()
        sample_header = _PERF_SAMPLES.match(stripped)
        if sample_header:
            reported_total += _sample_count(sample_header[1])
            continue
        if stripped.startswith("#"):
            header = stripped.lstrip("# ").split()
            if header and header[0] in ("Overhead", "Children", "Self"):
                count_columns = [value.lower() for value in header if value in ("Samples", "Period")]
            continue
        if not stripped:
            pending_command = None
            continue

        row = _perf_report_row(stripped, count_columns)
        if row is not None:
            key, overhead, samples = row
            report[key] += overhead
            report_samples += samples
            continue

        event = _PERF_SCRIPT.match(line)
        if event:
            script_samples += 1
            pending_command = event["command"]
            frame = event["frame"]
        elif pending_command is not None and line[0].isspace():
            frame = line
        else:
            pending_command = None
            continue
        key = _perf_script_key(pending_command, frame)
        if key is not None:
            script[key] += 1
            pending_command = None

    if report or reported_total:
        total_samples = reported_total or report_samples
        overheads = report
    else:
        total_samples = script_samples
        overheads = Counter({key: 100 * count / total_samples for key, count in script.items()})

    by_dso: Counter = Counter()
    for (_, dso, _), overhead in overheads.items():
        by_dso[dso] += overhead
    tool = shutil.which(f"{cfg.cross_compile}addr2line") if cfg else None
    top = []
    for (command, dso, symbol), overhead in overheads.most_common(max(0, top_n)):
        if tool and _RAW_ADDRESS.fullmatch(symbol):
            elf = _perf_elf(cfg, dso)
            if elf is not None:
                symbol = _symbolize(tool, elf, symbol)
        top.append({"overhead": round(overhead, 4), "command": command, "dso": dso, "symbol": symbol})

    return {
        "total_samples": total_samples,
        "top_hotspots": top,
        "by_dso": {dso: round(overhead, 4) for dso, overhead in by_dso.most_common()},
    }


_CONSOLE_ERROR = re.compile(
    r"Kernel panic|Oops|segfault|Out of memory|Call Trace|Permission denied|No such file",
    re.I,
)


def build_ai_brief(
    cfg: BoardConfig, strace_text=None, perf_text=None, console_log=None,
    gdb_bt=None, max_chars: int = 4000,
) -> Dict[str, Any]:
    """Collect diagnostic evidence in priority order and apply a character budget."""
    if max_chars < 0:
        raise ValueError("max_chars must be nonnegative")
    sections = {"Board": f"{cfg.name} ({cfg.arch}), Linux {cfg.kernel.version}"}
    if console_log is not None:
        errors = dict.fromkeys(
            line.strip() for line in _read_text(console_log).splitlines() if _CONSOLE_ERROR.search(line)
        )
        if errors:
            sections["Console"] = "\n".join(list(errors)[:12])
    if gdb_bt:
        if isinstance(gdb_bt, dict):
            frames = gdb_bt.get("payload", {}).get("stack")
            if frames:
                gdb_bt = "\n".join(
                    "#{level} {func} at {location}".format(
                        level=frame.get("level", "?"), func=frame.get("func", "??"),
                        location=frame.get("fullname", frame.get("from", frame.get("addr", "?"))),
                    )
                    for frame in (item["frame"] for item in frames[:12] if "frame" in item)
                )
            else:
                gdb_bt = json.dumps(gdb_bt, ensure_ascii=False)
        sections["GDB backtrace"] = str(gdb_bt)
    if strace_text is not None:
        trace = analyze_strace(strace_text)
        lines = [", ".join(f"{key}: {count}" for key, count in trace["summary"].items())]
        for key in ("signals", "missing_devices", "failed_ioctls", "permission_denied", "missing_libraries"):
            for item in trace[key][:4]:
                lines.append("- " + (item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)))
        lines.extend("- " + hint for hint in trace["hints"])
        sections["Strace"] = "\n".join(lines)
    if perf_text is not None:
        perf = analyze_perf(perf_text, cfg=cfg, top_n=5)
        lines = [f"Samples: {perf['total_samples']}"]
        lines.extend(
            "- {overhead:.2f}% {symbol} ({dso}, {command})".format(**item)
            for item in perf["top_hotspots"]
        )
        sections["Perf"] = "\n".join(lines)

    brief = "\n\n".join(f"## {title}\n{body}" for title, body in sections.items())
    truncated = len(brief) > max_chars
    if truncated:
        marker = "\n...[truncated]"
        brief = brief[:max(0, max_chars - len(marker))].rstrip() + marker[:max_chars]
    return {
        "board": cfg.name,
        "max_chars": max_chars,
        "length": len(brief),
        "truncated": truncated,
        "sections": sections,
        "brief": brief,
    }
