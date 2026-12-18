"""Run a board's QEMU guest and connect to its diagnostic interfaces."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from .config import BoardConfig, load_board_config, stub_schema


def _forwards(cfg: BoardConfig) -> Tuple[Tuple[int, int], ...]:
    ports = cfg.qemu.ports
    return ((ports.gdb, 2345), (ports.telnet, 2323), (ports.ssh, 22))


def _qemu_socket_path(path: Path, root: Path) -> str:
    # Linux limits sockaddr_un.sun_path to 108 bytes, including the terminator.
    return str(path) if len(os.fsencode(path)) < 108 else str(path.relative_to(root))


@contextmanager
def _unix_address(path: Path):
    if len(os.fsencode(path)) < 108:
        yield str(path)
    else:
        # Shorten the address without changing the process-wide working directory.
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield f"/proc/self/fd/{fd}/{path.name}"
        finally:
            os.close(fd)


def build_qemu_cmd(
    cfg: BoardConfig,
    background: bool = True,
    gui: bool = False,
    gdb_wait: bool = False,
    boot_mode: str = "diag",
    extra_args: Optional[List[str]] = None,
) -> List[str]:
    qemu, paths = cfg.qemu, cfg.paths
    machine = qemu.machine.split(",", 1)[0]
    if machine not in ("virt", "vexpress-a9"):
        raise ValueError(f"Unsupported QEMU machine: {qemu.machine}")
    if boot_mode not in ("diag", "full", "mtd"):
        raise ValueError(f"Unsupported boot mode: {boot_mode}")

    cmd = [qemu.binary, "-M", qemu.machine, "-smp", str(qemu.smp), "-m", f"{qemu.memory_mb}M"]
    if qemu.cpu:
        cmd += ["-cpu", qemu.cpu]
    cmd += ["-kernel", str(paths.out_kernel_dir / "zImage")]
    if machine == "vexpress-a9" and cfg.kernel.dtb:
        dtb = paths.out_kernel_dir / cfg.kernel.dtb
        if dtb.is_file():
            cmd += ["-dtb", str(dtb)]

    initrd = paths.out_rootfs_dir / "initramfs.cpio.gz"
    data = paths.out_rootfs_dir / "data.ext4"
    if machine == "vexpress-a9" and not initrd.exists() and data.is_file():
        cmd += ["-sd", str(data)]
    else:
        cmd += ["-initrd", str(initrd)]
        if machine == "virt" and data.is_file():
            cmd += [
                "-drive", f"file={data},format=raw,if=none,id=data",
                "-device", "virtio-blk-device,drive=data",
            ]

    cmdline = {"full": qemu.full_cmdline, "mtd": qemu.mtd_cmdline}.get(boot_mode) or qemu.cmdline
    cmd += ["-append", cmdline or f"console={qemu.console}"]
    forwarding = ",".join(f"hostfwd=tcp:127.0.0.1:{port}-:{guest}" for port, guest in _forwards(cfg))
    if machine == "virt":
        cmd += ["-netdev", f"user,id=net0,{forwarding}", "-device", "virtio-net-device,netdev=net0"]
    else:
        cmd += ["-nic", f"user,model=lan9118,{forwarding}"]

    if qemu.enable_9p:
        cmd += [
            "-fsdev", f"local,id=hostshare,path={paths.shared_dir},security_model=none",
            "-device", "virtio-9p-device,fsdev=hostshare,mount_tag=hostshare",
        ]
    bridges = qemu.serial_bridges if machine == "virt" else []
    if qemu.enable_virtio_serial or bridges:
        cmd += ["-device", "virtio-serial-device"]
    if qemu.enable_virtio_serial:
        address = _qemu_socket_path(paths.runtime_dir / "shell.sock", cfg.repo_root)
        cmd += [
            "-chardev", f"socket,id=gsh,path={address},server=on,wait=off",
            "-device", "virtconsole,chardev=gsh",
        ]
    for bridge in bridges:
        bridge_id = bridge["id"]
        path = paths.mocks_runtime_dir / bridge["socket"]
        path.resolve().relative_to(paths.mocks_runtime_dir.resolve())
        address = _qemu_socket_path(path, cfg.repo_root).replace(",", ",,")
        port_name = bridge.get("port_name")
        if port_name:
            port_name = port_name.replace(",", ",,")
            device = f"virtserialport,chardev={bridge_id},name={port_name}"
        else:
            device = f"virtconsole,chardev={bridge_id}"
        cmd += ["-chardev", f"socket,id={bridge_id},path={address},reconnect=1", "-device", device]
    address = _qemu_socket_path(paths.runtime_dir / "qmp.sock", cfg.repo_root)
    cmd += ["-qmp", f"unix:{address},server=on,wait=off", "-monitor", "none"]

    serial_log = paths.runtime_dir / "serial.log"
    if gui:
        gpu = "virtio-gpu-device"
        if qemu.display_width is not None and qemu.display_height is not None:
            gpu += f",xres={qemu.display_width},yres={qemu.display_height}"
        cmd += [
            "-vnc", qemu.vnc_display, "-device", gpu,
            "-device", "virtio-keyboard-device", "-device", "virtio-tablet-device",
            "-serial", f"file:{serial_log}",
        ]
    elif background:
        cmd += ["-display", "none", "-serial", f"file:{serial_log}"]
    else:
        cmd += [
            "-display", "none", "-chardev", f"stdio,id=ser0,mux=off,logfile={serial_log}",
            "-serial", "chardev:ser0",
        ]
    if gdb_wait:
        cmd += ["-s", "-S"]
    options = list(qemu.extra_args) + list(extra_args or [])
    if "-nographic" in options:
        raise ValueError("Use the configured QEMU display and serial options")
    return cmd + options


def build_docker_qemu_cmd(
    cfg: BoardConfig, qemu_cmd: List[str], *, cidfile: Optional[Path] = None
) -> List[str]:
    cmd = [
        "docker", "run", "--rm", "--security-opt", "systempaths=unconfined",
        "-v", f"{cfg.repo_root}:/workspace", "-w", "/workspace",
    ]
    if cidfile is not None:
        cmd += ["--cidfile", str(cidfile)]
    if "chardev:ser0" in qemu_cmd:
        cmd += ["-i"]
        if sys.stdin.isatty() and sys.stdout.isatty():
            cmd += ["-t"]
    ports = {port for port, _ in _forwards(cfg)}
    if "-s" in qemu_cmd:
        ports.add(1234)
    display = ""
    if "-vnc" in qemu_cmd:
        index = qemu_cmd.index("-vnc") + 1
        display = qemu_cmd[index].split(",", 1)[0].rsplit(":", 1)[-1]
        if display.isdecimal():
            ports.add(5900 + int(display))
    for port in sorted(ports):
        cmd += ["-p", f"127.0.0.1:{port}:{port}"]

    root = re.compile(re.escape(str(cfg.repo_root)) + r"(?=/|$)")
    # Shortened Unix socket paths are already relative to the /workspace working directory.
    args = [root.sub("/workspace", arg) for arg in qemu_cmd[1:]]
    # The bridge reaches the container's network interface. Host publications stay on loopback.
    for option in ("-netdev", "-nic"):
        if option in args:
            index = args.index(option) + 1
            args[index] = args[index].replace("hostfwd=tcp:127.0.0.1:", "hostfwd=tcp:0.0.0.0:")
    if "-vnc" in args and display.isdecimal():
        index = args.index("-vnc") + 1
        _, separator, options = args[index].partition(",")
        args[index] = f"0.0.0.0:{display}{separator}{options}"
    return cmd + [cfg.qemu.docker_image, Path(qemu_cmd[0]).name] + args


class QMPClient:
    def __init__(self, socket_path: Union[BoardConfig, Path, str], timeout: float = 5.0):
        if isinstance(socket_path, BoardConfig):
            self.path = socket_path.paths.runtime_dir / "qmp.sock"
            self._root = socket_path.repo_root
        else:
            self.path = Path(socket_path).absolute()
            self._root = None
            if len(self.path.parents) >= 4 and self.path.parent.name == "runtime" and self.path.parents[2].name == "out":
                self._root = self.path.parents[3]
        self.timeout = timeout
        self._socket: Optional[socket.socket] = None
        self._buffer = bytearray()
        self._id = 0
        self._lock = threading.Lock()

    def _close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        self._buffer.clear()

    def close(self) -> None:
        with self._lock:
            self._close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _receive(self, deadline: float) -> Dict[str, Any]:
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for QMP")
            self._socket.settimeout(remaining)
            chunk = self._socket.recv(65536)
            if not chunk:
                raise ConnectionError("QMP disconnected")
            self._buffer.extend(chunk)
        line, _, self._buffer = self._buffer.partition(b"\n")
        response = json.loads(line)
        if not isinstance(response, dict):
            raise ValueError("Invalid QMP message")
        return response

    def _request(self, name: str, arguments: Optional[Dict[str, Any]], deadline: float) -> Any:
        self._id += 1
        request = {"execute": name, "id": self._id}
        if arguments is not None:
            request["arguments"] = arguments
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out sending QMP command {name}")
        self._socket.settimeout(remaining)
        self._socket.sendall(json.dumps(request).encode() + b"\r\n")
        while True:
            response = self._receive(deadline)
            if response.get("id") != self._id:
                continue
            if "error" in response:
                raise RuntimeError(f"QMP {name}: {response['error']}")
            return response["return"]

    def _connect(self, deadline: float) -> None:
        if self._socket is not None:
            while time.monotonic() < deadline:
                if not select.select([self._socket], [], [], 0)[0]:
                    return
                try:
                    chunk = self._socket.recv(65536)
                except ConnectionError:
                    chunk = b""
                if not chunk:
                    self._close()
                    break
                self._buffer.extend(chunk)
                # Discard complete events left idle between commands.
                del self._buffer[:self._buffer.rfind(b"\n") + 1]
            else:
                raise TimeoutError("Timed out draining QMP events")

        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.settimeout(self.timeout)
        with _unix_address(self.path) as address:
            self._socket.connect(address)
        if "QMP" not in self._receive(deadline):
            raise ValueError("Invalid QMP greeting")
        self._request("qmp_capabilities", None, deadline)

    def command(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        with self._lock:
            deadline = time.monotonic() + self.timeout
            try:
                self._connect(deadline)
            except (OSError, ValueError, KeyError, RuntimeError):
                self._close()
                raise
            try:
                # A dropped response does not establish whether QEMU executed the request.
                return self._request(name, arguments, deadline)
            except (OSError, ValueError, KeyError):
                self._close()
                raise

    def query_status(self):
        return self.command("query-status")

    def screendump(self, output_path: Optional[Union[Path, str]] = None) -> Path:
        output = Path(output_path).absolute() if output_path is not None else self.path.with_name("screen.ppm")
        filename = output
        if self._root is not None:
            with suppress(ValueError):
                filename = output.relative_to(self._root)
        self.command("screendump", {"filename": str(filename)})
        return output

    def send_key(self, keys: List[str]):
        return self.command("send-key", {"keys": [{"type": "qcode", "data": key} for key in keys]})

    def pointer_event(self, x: int, y: int, button: str = "left", pressed: bool = True):
        """Send absolute QEMU tablet coordinates in the range 0..32767."""
        events = [
            {"type": "abs", "data": {"axis": "x", "value": x}},
            {"type": "abs", "data": {"axis": "y", "value": y}},
            {"type": "btn", "data": {"button": button, "down": pressed}},
        ]
        return self.command("input-send-event", {"events": events})

    def system_powerdown(self):
        return self.command("system_powerdown")

    def stop(self):
        return self.command("stop")

    def cont(self):
        return self.command("cont")

    def quit(self):
        try:
            return self.command("quit")
        finally:
            self.close()


class GuestShellSession:
    def __init__(self, cfg: BoardConfig, allow_telnet: bool = True, timeout: float = 10.0):
        self.cfg = cfg
        self.allow_telnet = allow_telnet
        self.timeout = timeout
        self._socket: Optional[socket.socket] = None
        self._telnet = False
        self._iac = bytearray()
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()

    def _connect(self, timeout: float) -> socket.socket:
        if self._socket is not None:
            return self._socket
        deadline = time.monotonic() + timeout
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(timeout)
        try:
            with _unix_address(self.cfg.paths.runtime_dir / "shell.sock") as address:
                conn.connect(address)
        except OSError:
            conn.close()
            if not self.allow_telnet:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out connecting to the guest shell")
            conn = socket.create_connection(("127.0.0.1", self.cfg.qemu.ports.telnet), remaining)
            self._telnet = True
        else:
            self._telnet = False
        self._socket = conn
        return conn

    def close(self) -> None:
        with self._write_lock:
            if self._socket is not None:
                self._socket.close()
                self._socket = None
            self._iac.clear()

    def reconnect(self) -> None:
        with self._lock:
            self.close()
            self._connect(self.timeout)

    def _write(self, conn: socket.socket, data: bytes) -> None:
        with self._write_lock:
            conn.sendall(data)

    def _read(self, conn: socket.socket) -> bytes:
        chunk = conn.recv(65536)
        if not chunk:
            raise ConnectionError("Guest shell disconnected")
        if not self._telnet:
            return chunk

        data = self._iac + chunk
        self._iac.clear()
        output = bytearray()
        replies = bytearray()
        index = 0
        while index < len(data):
            if data[index] != 255:
                output.append(data[index])
                index += 1
                continue
            if index + 1 == len(data):
                break
            code = data[index + 1]
            if code == 250:  # Subnegotiation ends at an unescaped IAC SE.
                end = index + 2
                while (end := data.find(b"\xff", end)) != -1:
                    if end + 1 >= len(data) or data[end + 1] == 240:
                        break
                    end += 2
                if end < 0 or end + 1 >= len(data):
                    break
                index = end + 2
                continue
            if code in (251, 252, 253, 254):
                if index + 2 >= len(data):
                    break
                if code in (251, 253):
                    replies.extend((255, 254 if code == 251 else 252, data[index + 2]))
                index += 3
                continue
            if code == 255:
                output.append(255)
            index += 2
        self._iac.extend(data[index:])
        if replies:
            self._write(conn, replies)
        return bytes(output)

    def exec(self, cmd: str, timeout: Optional[float] = None, background: bool = False) -> Dict[str, Any]:
        timeout = self.timeout if timeout is None else timeout
        if timeout <= 0:
            raise ValueError("Guest shell timeout must be positive")
        token = uuid.uuid4().hex
        begin = f"__TBUSOS_BEGIN_{token}__"
        done = f"__TBUSOS_DONE_{token}__"
        start_line = re.compile(rb"(?m)^" + begin.encode() + rb"\r?\n")
        end_line = re.compile(rb"\r?\n" + done.encode() + rb":([0-9]+)\r?\n")
        log_path = f"/tmp/tbusos_bg_{token}.log"
        if background:
            cmd = f"nohup sh -c {shlex.quote(cmd)} >{log_path} 2>&1 </dev/null & echo $!"
        # Encode line breaks in the command so the interactive terminal sees a single line.
        payload = shlex.quote(cmd.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n"))
        script = (
            f"finish() {{ printf '\\n{done}:%d\\n' \"$1\"; }}; "
            "trap 'finish 130; exit 130' INT; "
            f"printf '\\n{begin}\\n'; sh -c \"$(printf '%b' {payload})\"; finish \"$?\""
        )
        # Keep physical lines below the guest terminal's canonical input limit.
        fragments = (shlex.quote(script[i:i + 512]) for i in range(0, len(script), 512))
        wrapper = ("sh -c " + "\\\n".join(fragments) + "\n").encode()

        with self._lock:
            deadline = time.monotonic() + timeout
            conn = self._connect(timeout)
            started = False
            received = bytearray()
            try:
                while select.select([conn], [], [], 0)[0]:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out draining the guest shell")
                    self._read(conn)
                conn.settimeout(max(0.001, deadline - time.monotonic()))
                self._write(conn, wrapper.replace(b"\xff", b"\xff\xff") if self._telnet else wrapper)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([conn], [], [], remaining)[0]:
                        raise TimeoutError("Timed out waiting for the guest command")
                    received.extend(self._read(conn))
                    if not started:
                        marker = start_line.search(received)
                        if marker is None:
                            continue
                        del received[:marker.end()]
                        started = True
                    marker = end_line.search(received)
                    if marker is not None:
                        output = received[:marker.start()].decode(errors="replace").replace("\r\n", "\n")
                        result = {"output": output, "exit_code": int(marker[1])}
                        if background:
                            result.update(
                                pid=int(output.strip()) if output.strip().isdecimal() else None,
                                log_path=log_path,
                            )
                        return result
            except TimeoutError:
                with suppress(OSError):
                    self.send_ctrl_c()
                raise
            except OSError:
                self.close()
                raise

    def send_ctrl_c(self) -> None:
        conn = self._socket
        if conn is not None:
            self._write(conn, b"\x03")

    def read_console_tail(self, lines: int = 80) -> str:
        try:
            with (self.cfg.paths.runtime_dir / "serial.log").open(encoding="utf-8", errors="replace") as log:
                return "".join(deque(log, maxlen=lines))
        except FileNotFoundError:
            return ""


# Keep the public checksum helpers available at their original import path.
compute_lrc = stub_schema.compute_lrc
encode_lrc_hex = stub_schema.encode_lrc_hex


def _fallback_rule(rules, data):
    text = data.decode(errors="replace")
    for rule in rules:
        if rule.regex is not None and rule.regex.search(text):
            return rule
    return next((rule for rule in rules if rule.default), None)


def _frame_rule(rules, payload):
    for rule in rules:
        if rule.exact == payload:
            return rule
    for rule in rules:
        if rule.checks and all(payload.startswith(value, offset) for offset, value in rule.checks):
            return rule
    return _fallback_rule(rules, payload)


def _expand_template(template: stub_schema.Template, request: bytes, limit: int) -> bytes:
    result = bytearray()
    checksum = 0
    for part in template:
        if isinstance(part, slice):
            if part.stop > len(request):
                raise ValueError("template_out_of_range")
            data = memoryview(request)[part]
        elif part is None:
            data = bytes([checksum])
        else:
            data = part
        if len(result) + len(data) > limit:
            raise ValueError("reply_too_large")
        result.extend(data)
        checksum ^= compute_lrc(data)
    return bytes(result)


class PeripheralStubServer:
    def __init__(self, cfg: BoardConfig, mocks_path: Optional[Union[Path, str]] = None):
        self.runtime = cfg.paths.mocks_runtime_dir
        path = Path(mocks_path) if mocks_path is not None else cfg.mocks_path
        self.endpoints = stub_schema.load_mocks_config(path, self.runtime) if path is not None else ()
        self._stopping = threading.Event()
        self._listeners: List[socket.socket] = []
        self._workers: List[threading.Thread] = []
        self._acceptors: List[threading.Thread] = []
        self._connections: Dict[socket.socket, stub_schema.Endpoint] = {}
        self._paths: Dict[Path, int] = {}
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()

    def _bind(self, listener: socket.socket, endpoint: stub_schema.Endpoint) -> None:
        if endpoint.transport == "tcp":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((endpoint.host, endpoint.port))
            return

        path = self.runtime / endpoint.path
        path.resolve().relative_to(self.runtime.resolve())
        path.parent.mkdir(parents=True, exist_ok=True)
        with _unix_address(path) as address:
            if path.exists():
                if not stat.S_ISSOCK(path.lstat().st_mode):
                    raise FileExistsError(f"Stub endpoint path is in use: {path}")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.2)
                    try:
                        probe.connect(address)
                    except ConnectionRefusedError:
                        path.unlink()
                    else:
                        raise OSError(f"Stub endpoint is already listening: {path}")
            listener.bind(address)
            self._paths[path] = path.stat().st_ino

    def start(self) -> None:
        if self._listeners:
            return
        self.runtime.mkdir(parents=True, exist_ok=True)
        self._stopping.clear()
        try:
            for endpoint in self.endpoints:
                family = socket.AF_UNIX if endpoint.transport == "unix" else socket.AF_INET
                listener = socket.socket(family)
                self._listeners.append(listener)
                self._bind(listener, endpoint)
                listener.listen()
                listener.settimeout(0.2)
                self._acceptors.append(threading.Thread(
                    target=self._accept, args=(listener, endpoint), daemon=True,
                ))
            for acceptor in self._acceptors:
                acceptor.start()
        except BaseException:
            self.stop()
            raise

    def _accept(self, listener: socket.socket, endpoint: stub_schema.Endpoint) -> None:
        while not self._stopping.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                if endpoint.framing:
                    active = sum(ep is endpoint for ep in self._connections.values())
                    if active >= endpoint.framing.max_connections:
                        conn.close()
                        continue
                self._connections[conn] = endpoint
                self._workers = [worker for worker in self._workers if worker.is_alive()]
                worker = threading.Thread(target=self._serve, args=(conn, endpoint), daemon=True)
                self._workers.append(worker)
                worker.start()

    def _log(self, endpoint: str, direction: str, data: bytes, rule: str = "", **details) -> None:
        entry = {"time": time.time(), "endpoint": endpoint, "direction": direction, "hex": data.hex()}
        entry.update(details)
        if rule:
            entry["rule"] = rule
        with self._log_lock, (self.runtime / "stub.log").open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")

    def _serve(self, conn: socket.socket, endpoint: stub_schema.Endpoint) -> None:
        pending = bytearray()
        consume = self._consume_frames if endpoint.framing else self._consume_raw
        try:
            if endpoint.framing:
                conn.settimeout(endpoint.framing.idle_timeout_ms / 1000)
            while not self._stopping.is_set():
                data = conn.recv(65536)
                if not data:
                    if endpoint.framing and pending and not self._stopping.is_set():
                        self._log(endpoint.name, "error", pending, reason="truncated_frame")
                    return
                self._log(endpoint.name, "rx", data)
                pending.extend(data)
                if not consume(conn, endpoint, pending):
                    return
        except OSError:
            return
        finally:
            with self._lock:
                self._connections.pop(conn, None)
            conn.close()

    def _consume_raw(self, conn, endpoint, pending) -> bool:
        # Exact rules can span reads. Regex and default use the accumulated chunk.
        rules = endpoint.rules
        while pending:
            rule = next((r for r in rules if r.exact and pending.startswith(r.exact)), None)
            if rule is not None:
                del pending[:len(rule.exact)]
            else:
                if any(r.exact and r.exact.startswith(pending) for r in rules):
                    break
                rule = _fallback_rule(rules, pending)
                pending.clear()
            if rule and not self._respond(conn, endpoint, rule, b""):
                return False
        return True

    def _consume_frames(self, conn, endpoint, pending) -> bool:
        framing = endpoint.framing
        width = framing.header_bytes
        while len(pending) >= width and not self._stopping.is_set():
            size = int.from_bytes(pending[:width], framing.endian)
            if framing.includes_header:
                size -= width
            if size < 0 or size > framing.max_frame_bytes:
                reason = "invalid_frame_length" if size < 0 else "frame_too_large"
                self._log(endpoint.name, "error", pending[:width], reason=reason)
                return False
            if len(pending) < width + size:
                break
            payload = bytes(pending[width:width + size])
            del pending[:width + size]
            self._log(endpoint.name, "frame_rx", payload)
            rule = _frame_rule(endpoint.rules, payload)
            if rule and not self._respond(conn, endpoint, rule, payload):
                return False
        return True

    def _respond(self, conn, endpoint, rule, payload) -> bool:
        framing = endpoint.framing
        wire = rule.reply
        if rule.template:
            try:
                wire = _expand_template(rule.template, payload, framing.max_frame_bytes)
            except ValueError as exc:
                self._log(endpoint.name, "error", payload, rule.name, reason=str(exc))
                return not rule.disconnect
        if framing and not rule.raw_reply and (wire or rule.empty_frame):
            size = len(wire) + (framing.header_bytes if framing.includes_header else 0)
            wire = size.to_bytes(framing.header_bytes, framing.endian) + wire
        wire = wire[:rule.partial_bytes]
        if self._stopping.wait(rule.delay):
            if wire:
                self._log(endpoint.name, "tx_aborted", b"", rule.name, stage="delay")
            return False
        if wire and not self._send(conn, endpoint.name, rule, wire):
            return False
        return not rule.disconnect

    def _send(self, conn, name, rule, wire) -> bool:
        # sendall cannot report how much was submitted before an error.
        view = memoryview(wire)
        step = rule.chunk_bytes or len(wire)
        sent = 0
        stage = "send"
        try:
            while sent < len(wire):
                end = min(sent + step, len(wire))
                while sent < end:
                    if self._stopping.is_set():
                        raise ConnectionAbortedError
                    count = conn.send(view[sent:end])
                    if not count:
                        raise ConnectionAbortedError
                    sent += count
                if sent < len(wire):
                    stage = "chunk_delay"
                    self._wait_for_chunk(conn, rule.chunk_delay)
                    stage = "send"
        except OSError:
            self._log(name, "tx_aborted", wire[:sent], rule.name, stage=stage)
            return False
        self._log(name, "tx", wire, rule.name)
        return True

    def _wait_for_chunk(self, conn, delay):
        # TCP can accept another write after FIN. Watch for a peer closing
        # between chunks without consuming pipelined requests.
        poller = select.poll()
        poller.register(conn, select.POLLRDHUP)
        deadline = time.monotonic() + delay
        while True:
            if poller.poll(0) or self._stopping.is_set():
                raise ConnectionAbortedError
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stopping.wait(min(remaining, 0.05))

    def stop(self) -> None:
        self._stopping.set()
        for listener in self._listeners:
            listener.close()
        for acceptor in self._acceptors:
            if acceptor.ident is not None:
                acceptor.join()
        with self._lock:
            for conn in self._connections:
                with suppress(OSError):
                    conn.shutdown(socket.SHUT_RDWR)
        for worker in self._workers:
            worker.join()
        for path, inode in self._paths.items():
            with suppress(FileNotFoundError):
                if path.lstat().st_ino == inode:
                    path.unlink()
        self._listeners.clear()
        self._acceptors.clear()
        self._workers.clear()
        self._paths.clear()


@contextmanager
def _vm_lock(cfg: BoardConfig):
    runtime = cfg.paths.runtime_dir
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "vm.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _process_start(pid: int) -> Optional[str]:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        return None


def _record_process(pidfile: Path, proc: subprocess.Popen) -> None:
    start = _process_start(proc.pid)
    if start is None:
        raise RuntimeError(f"Process {proc.pid} exited during startup")
    pidfile.with_suffix(".start").write_text(start, encoding="ascii")
    pidfile.write_text(f"{proc.pid}\n", encoding="ascii")


def _read_process(pidfile: Path) -> Optional[int]:
    try:
        pid = int(pidfile.read_text(encoding="ascii"))
        start = pidfile.with_suffix(".start").read_text(encoding="ascii")
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and _process_start(pid) == start else None


def _clear_process(pidfile: Path) -> None:
    pidfile.unlink(missing_ok=True)
    pidfile.with_suffix(".start").unlink(missing_ok=True)


def _wait_for_exit(pidfile: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while _read_process(pidfile) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _terminate(pidfile: Path) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        pid = _read_process(pidfile)
        if pid is None:
            break
        with suppress(ProcessLookupError):
            os.kill(pid, sig)
        if _wait_for_exit(pidfile, 2.0):
            break
    if _read_process(pidfile) is not None:
        raise RuntimeError(f"Could not stop process recorded in {pidfile}")
    _clear_process(pidfile)


def vm_status(cfg: BoardConfig) -> Dict[str, Any]:
    runtime = cfg.paths.runtime_dir
    pid = _read_process(runtime / "qemu.pid")
    return {
        "board": cfg.name, "running": pid is not None, "pid": pid,
        "stub_pid": _read_process(runtime / "stub.pid"),
        "serial_log": str(runtime / "serial.log"),
        "qmp_socket": str(runtime / "qmp.sock"),
        "shell_socket": str(runtime / "shell.sock"),
    }


def _stop_vm(cfg: BoardConfig) -> None:
    runtime = cfg.paths.runtime_dir
    pidfile, cidfile = runtime / "qemu.pid", runtime / "qemu.cid"
    pid = _read_process(pidfile)
    quit_sent = False
    if pid is not None or cidfile.exists():
        with QMPClient(cfg, timeout=1.0) as client, suppress(OSError, RuntimeError):
            client.quit()
            quit_sent = True
    exited = _wait_for_exit(pidfile, 2.0) if quit_sent else False
    try:
        if cidfile.exists() and not (pid is not None and exited):
            container = cidfile.read_text(encoding="ascii").strip()
            if re.fullmatch(r"[0-9a-f]{64}", container):
                result = subprocess.run(
                    ["docker", "stop", "-t", "2", container], timeout=6,
                    capture_output=True, text=True,
                )
                if result.returncode and "No such container" not in result.stderr:
                    raise RuntimeError(f"Docker could not stop QEMU: {result.stderr.strip()}")
        _terminate(pidfile)
    finally:
        _terminate(runtime / "stub.pid")
    for path in (runtime / "qmp.sock", runtime / "shell.sock", cidfile):
        path.unlink(missing_ok=True)


def stop_vm(cfg: BoardConfig) -> Dict[str, Any]:
    with _vm_lock(cfg):
        _stop_vm(cfg)
        return vm_status(cfg)


def _start_stub(cfg: BoardConfig) -> subprocess.Popen:
    runtime = cfg.paths.runtime_dir
    # Wait for the child to bind every endpoint before starting QEMU.
    with (runtime / "stub.stderr.log").open("ab") as errors:
        proc = subprocess.Popen(
            [sys.executable, "-m", "tbusos.run", "--serve-stub", cfg.name],
            cwd=cfg.repo_root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
            start_new_session=True,
        )
    try:
        if not select.select([proc.stdout], [], [], 5.0)[0] or proc.stdout.read(1) != b"1":
            raise RuntimeError(f"Stub failed to start. See {runtime / 'stub.stderr.log'}")
        _record_process(runtime / "stub.pid", proc)
    except BaseException:
        _end_child(proc)
        raise
    finally:
        proc.stdout.close()
    return proc


def _end_child(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def start_vm(
    cfg: BoardConfig,
    background: bool = True,
    gui: bool = False,
    gdb_wait: bool = False,
    boot_mode: str = "diag",
    extra_args: Optional[List[str]] = None,
    docker: bool = False,
    stub: bool = False,
    allow_docker_fallback: bool = True,
) -> Dict[str, Any]:
    runtime = cfg.paths.runtime_dir
    pidfile, cidfile = runtime / "qemu.pid", runtime / "qemu.cid"
    with _vm_lock(cfg):
        if _read_process(pidfile) is not None:
            raise RuntimeError(f"QEMU is already running for {cfg.name}")
        _stop_vm(cfg)
        cfg.paths.shared_dir.mkdir(parents=True, exist_ok=True)
        cfg.paths.mocks_runtime_dir.mkdir(parents=True, exist_ok=True)
        cmd = build_qemu_cmd(cfg, background, gui, gdb_wait, boot_mode, extra_args)
        for option in ("-kernel", "-initrd", "-sd"):
            if option in cmd:
                artifact = Path(cmd[cmd.index(option) + 1])
                if not artifact.is_file():
                    raise FileNotFoundError(f"Build artifact not found: {artifact}")
        if shutil.which(cfg.qemu.binary) is None:
            if not (docker or allow_docker_fallback):
                raise FileNotFoundError(f"QEMU not found: {cfg.qemu.binary}")
            docker = True
        if docker:
            cmd = build_docker_qemu_cmd(cfg, cmd, cidfile=cidfile)

        proc = stub_proc = None
        try:
            if stub:
                stub_proc = _start_stub(cfg)
            log_path = runtime / "qemu.log"
            hint = f"See {log_path}" if background else "See QEMU output"
            with (log_path.open("wb") if background else nullcontext()) as log:
                proc = subprocess.Popen(
                    cmd, cwd=cfg.repo_root, start_new_session=background,
                    stdin=subprocess.DEVNULL if background else None,
                    stdout=log, stderr=log,
                )
            _record_process(pidfile, proc)
            deadline = time.monotonic() + 15.0
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f"QEMU exited with code {proc.returncode}. {hint}")
                try:
                    with QMPClient(cfg, timeout=0.25) as client:
                        client.query_status()
                    break
                except (OSError, RuntimeError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"QMP did not become ready. {hint}")
                    time.sleep(0.05)
        except BaseException:
            try:
                _stop_vm(cfg)
            finally:
                for child in (proc, stub_proc):
                    if child is not None:
                        _end_child(child)
            raise

        if background:
            for child in (proc, stub_proc):
                if child is not None:
                    threading.Thread(target=child.wait, daemon=True).start()
            return vm_status(cfg)

    if stub_proc is not None:
        threading.Thread(target=stub_proc.wait, daemon=True).start()
    try:
        proc.wait()
    finally:
        with _vm_lock(cfg):
            # A different caller may have stopped and replaced this process.
            if pidfile.exists() and pidfile.read_text(encoding="ascii").strip() == str(proc.pid):
                _stop_vm(cfg)
    result = vm_status(cfg)
    result["exit_code"] = proc.returncode
    return result


def _serve_stub() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve-stub", required=True)
    args = parser.parse_args()
    server = PeripheralStubServer(load_board_config(args.serve_stub))
    stopping = threading.Event()

    def request_stop(*_):
        stopping.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        server.start()
        print("1", flush=True)
        stopping.wait()
    finally:
        server.stop()


if __name__ == "__main__":
    _serve_stub()
