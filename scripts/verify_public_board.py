#!/usr/bin/env python3
"""Verify a public TbusOS board in a dedicated checkout (Linux)."""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid

# The zipapp already has the archive on sys.path. Prefer the checkout over
# installed versions when invoked directly, even from another directory.
HERE = Path(__file__).resolve().parent
if HERE.name == "scripts" and str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

from tbusos.build import _artifact_info, build_board
from tbusos.config import doctor, load_board_config, validate_board_config
from tbusos.debug import GdbMiSession
from tbusos.run import GuestShellSession, build_docker_qemu_cmd, build_qemu_cmd, vm_status


BOARDS = ("demo-armv7", "vexpress-a9")
STEPS = ("config_validate", "config_doctor", "build", "artifacts",
         "port_and_instance_check", "boot_and_shell", "gdb_probe", "cleanup")
TARGET = "127.0.0.1:1234"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _public_config(root, board):
    public = root / "boards" / board / "board.yaml"
    override = root / "boards/local" / board / "board.yaml"
    if override.exists() or override.is_symlink():
        raise ValueError("Refusing local board override")
    if not public.is_file() or public.resolve() != public:
        raise ValueError("Expected a public board.yaml without symlinks")
    cfg = load_board_config(board, root)
    if cfg.is_local is not False or cfg.config_path != public:
        raise ValueError("Refusing non-public board configuration")
    return cfg


def _validate(cfg, step):
    result = validate_board_config(cfg)
    step.update(is_local=cfg.is_local, validation=result)
    if result["ok"] is not True:
        raise ValueError(", ".join(result["errors"]))
    demo = cfg.name == "demo-armv7"
    if cfg.qemu.enable_virtio_serial is not demo:
        raise ValueError("Unexpected serial channel for public board")
    if cfg.qemu.machine.split(",")[0] != ("virt" if demo else "vexpress-a9"):
        raise ValueError("Unexpected QEMU machine for public board")
    if not demo and not cfg.kernel.dtb:
        raise ValueError("vexpress-a9 requires a DTB")
    if cfg.paths.out_dir.resolve() != cfg.paths.out_dir:
        raise ValueError("Unsafe board output directory")


def _doctor(cfg, args, step):
    result = doctor(cfg)
    step.update(doctor=result, scope="runtime" if args.skip_build else "build and runtime")
    errors = [item["name"] for item in result["checks"] if item["status"] == "error"]
    if args.skip_build:
        errors = [name for name in errors if name in ("python", "pyyaml", "board.yaml")]
    tool = "docker" if args.docker else cfg.qemu.binary
    if not shutil.which(tool):
        errors.append(tool)
    if errors or (not args.skip_build and result["ok"] is not True):
        raise RuntimeError("Doctor failed: " + ", ".join(errors))


def _build(root, board):
    cfg = _public_config(Path(root), board)
    _validate(cfg, {})
    built = build_board(cfg)
    if not {"kernel", "rootfs"} <= built.keys():
        raise RuntimeError("Build did not produce both kernel and rootfs")


def _run_build(cfg, timeout):
    # Isolate make and its descendants, and keep compiler output off JSON stdout.
    command = [
        sys.executable, "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from verify_public_board import _build; _build(*sys.argv[2:])",
        str(HERE), str(cfg.repo_root), cfg.name,
    ]
    proc = subprocess.Popen(command, cwd=cfg.repo_root, stdout=sys.stderr, start_new_session=True)
    try:
        code = proc.wait(timeout=timeout)
    except BaseException:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        raise
    if code:
        raise RuntimeError(f"build_board failed (exit {code}), see stderr")


def _artifacts(cfg, artifacts, docker):
    paths = cfg.paths
    files = {"zImage": paths.out_kernel_dir / "zImage",
             "vmlinux": paths.out_kernel_dir / "vmlinux",
             "initramfs.cpio.gz": paths.out_rootfs_dir / "initramfs.cpio.gz",
             "data.ext4": paths.out_rootfs_dir / "data.ext4"}
    dtb = cfg.kernel.dtb
    if dtb:
        if Path(dtb).name != dtb or dtb in files:
            raise ValueError("Expected a distinct DTB filename")
        files[dtb] = paths.out_kernel_dir / dtb
    for name, path in files.items():
        if path.resolve() != path or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing, empty or unsafe artifact: {path}")
        artifacts[name] = _artifact_info(path)

    # With an initrd the engine omits the SD drive on vexpress. Attach it
    # explicitly. vmlinux is consumed by GDB, not by the boot loader.
    extra = ["-s"] if docker else ["-gdb", f"tcp:{TARGET}"]
    if cfg.name == "vexpress-a9":
        extra += ["-sd", str(files["data.ext4"])]
    cmd = build_qemu_cmd(cfg, background=cfg.qemu.enable_virtio_serial, extra_args=extra)
    expected = {"-kernel": files["zImage"], "-initrd": files["initramfs.cpio.gz"]}
    if dtb:
        expected["-dtb"] = files[dtb]
    if cfg.name == "vexpress-a9":
        expected["-sd"] = files["data.ext4"]
    else:
        expected["-drive"] = f"file={files['data.ext4']},format=raw,if=none,id=data"
    for flag, path in expected.items():
        if cmd.count(flag) != 1 or cmd[cmd.index(flag) + 1] != str(path):
            raise ValueError(f"QEMU artifact mismatch: {flag}")
    return cmd


def _preflight(cfg, step):
    status = vm_status(cfg)
    ports = dict(asdict(cfg.qemu.ports), kernel_gdb=1234)
    step.update(instance=status, ports=ports)
    if status["running"] or status.get("stub_pid"):
        raise RuntimeError("Existing board instance is running")
    if len(set(ports.values())) != len(ports):
        raise ValueError("Duplicate host ports")
    for name, port in ports.items():
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"{name} port {port} unavailable: {exc}") from exc


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Step timed out")
    return left


def _alive(proc):
    if proc.poll() is not None:
        raise RuntimeError(f"QEMU exited with code {proc.returncode}")


def _virtio(cfg, proc, marker, deadline):
    session = GuestShellSession(cfg, allow_telnet=False)
    try:
        while True:
            _alive(proc)
            left = _remaining(deadline)
            try:
                return session.exec(f"echo {marker}", timeout=min(left, 2.0))
            except (OSError, socket.timeout):
                # The socket can be listening before init opens /dev/hvc0.
                time.sleep(min(0.05, left))
    finally:
        session.close()


def _serial(proc, marker, deadline):
    # Require separate complete output lines. A console echo of the command
    # itself must never count as a successful execution. Avoid quotes so a
    # truncated byte on a small UART RX FIFO cannot trap the shell in "> ".
    command = f"echo; echo {marker}; echo rc_{marker}=$?\n".encode()
    response = re.compile(rb"(?m)^" + marker.encode() + rb"\r?\nrc_" +
                          marker.encode() + rb"=(\d+)\r?\n")
    data = b""
    retry = time.monotonic() + 2.0
    while True:
        _alive(proc)
        left = _remaining(deadline)
        wait = max(0, retry - time.monotonic())
        if select.select([proc.stdout], [], [], min(wait, left))[0]:
            chunk = os.read(proc.stdout.fileno(), 8192)
            if not chunk:
                raise EOFError("QEMU serial stream closed")
            data = (data + chunk)[-32768:]
            match = response.search(data)
            if match:
                return {"output": match[0].decode().strip(), "exit_code": int(match[1])}
            if b"TBUSOS_READY" in chunk:
                retry = 0
        if time.monotonic() >= retry and select.select([], [proc.stdin], [], min(left, 0.1))[1]:
            # Pace writes so a 16-byte hardware UART RX FIFO (e.g. PL011) does not overrun.
            for offset in range(0, len(command), 8):
                if not select.select([], [proc.stdin], [], min(_remaining(deadline), 0.1))[1]:
                    break
                proc.stdin.write(command[offset:offset + 8])
                proc.stdin.flush()
                if offset + 8 < len(command):
                    time.sleep(0.01)
            retry = time.monotonic() + 1.5


def _probe(cfg, args, step, proc):
    if args.gdb_binary:
        binary = shutil.which(args.gdb_binary)
    else:
        binary = shutil.which("arm-linux-gnueabi-gdb") or shutil.which("gdb-multiarch")
    if not binary:
        raise FileNotFoundError("GDB executable unavailable")
    binary = os.path.abspath(binary)
    symbols = str(cfg.paths.out_kernel_dir / "vmlinux")
    step.update(binary=binary, target=TARGET, symbols=symbols)
    session = GdbMiSession(binary, cwd=cfg.repo_root)
    deadline = time.monotonic() + args.timeout
    try:
        for command, expected in (
            ("-file-exec-and-symbols " + json.dumps(symbols, ensure_ascii=False), "done"),
            ("-target-select remote " + TARGET, "connected"),
            ("-stack-list-frames 0 0", "done"),
        ):
            _alive(proc)
            reply = session.raw_mi(command, timeout=_remaining(deadline))
            step.setdefault("responses", []).append(reply["raw"][:1024])
            if reply["status"] != expected:
                raise RuntimeError(f"GDB failed: {command}")
        stack = reply["payload"].get("stack") or []
        frame = stack[0].get("frame", {}) if stack else {}
        if not re.fullmatch(r"0x[0-9a-fA-F]+", frame.get("addr", "")):
            raise RuntimeError("Missing target frame address")
        step["frame"] = frame
        _alive(proc)
    finally:
        session.close()


class Run:
    """Keep ownership separate from the board's normal pidfiles and sockets."""

    def __init__(self, run_id):
        self.run_id = run_id
        self.directory = self.proc = self.cidfile = None

    def workspace(self, cfg):
        directory = cfg.paths.out_dir / ("verify-" + self.run_id)
        directory.mkdir(mode=0o700, parents=True)
        self.directory = directory
        paths = replace(cfg.paths, runtime_dir=directory, shared_dir=directory / "shared",
                        mocks_runtime_dir=directory / "mocks")
        paths.shared_dir.mkdir()
        paths.mocks_runtime_dir.mkdir()
        return replace(cfg, paths=paths)

    def boot(self, cfg, cmd, args, step):
        virtio = cfg.qemu.enable_virtio_serial
        sockets = ["qmp.sock"] + (["shell.sock"] if virtio else [])
        step.update(channel="virtio-serial" if virtio else "serial-stdio",
                    sockets=[str(self.directory / name) for name in sockets])
        if args.docker:
            self.cidfile = self.directory / "qemu.cid"
            step["cidfile"] = str(self.cidfile)
            cmd = build_docker_qemu_cmd(cfg, cmd, cidfile=self.cidfile)
            # Docker stdin is a pipe, even if the calling terminal is interactive.
            if "-t" in cmd:
                cmd.remove("-t")
        marker = "TBUSOS_" + uuid.uuid4().hex
        step.update(command=cmd, marker=marker)
        deadline = time.monotonic() + args.timeout
        stream = subprocess.DEVNULL if virtio else subprocess.PIPE
        self.proc = subprocess.Popen(cmd, cwd=cfg.repo_root, stdin=stream, stdout=stream,
                                     stderr=sys.stderr, start_new_session=True)
        step["pid"] = self.proc.pid
        result = (_virtio(cfg, self.proc, marker, deadline) if virtio
                  else _serial(self.proc, marker, deadline))
        step.update(result)
        if result["exit_code"] != 0 or marker not in result["output"].splitlines():
            raise RuntimeError("Guest marker or exit code mismatch")
        _alive(self.proc)
        if self.cidfile:
            step["cid"] = self._container_id()

    def _container_id(self, *, cleanup=False):
        cid = self.cidfile.read_text(encoding="ascii").strip()
        if cleanup and not cid and self.proc.poll() is not None:
            # docker run can exit before assigning a container ID.
            return None
        if not re.fullmatch("[0-9a-f]{64}", cid):
            raise ValueError("Invalid Docker container ID")
        return cid

    def _remove_container(self):
        cid = self._container_id(cleanup=True)
        if cid is None:
            return None
        result = subprocess.run(["docker", "rm", "-f", cid], timeout=5,
                                capture_output=True, text=True)
        # --rm may already have removed the container after a guest crash.
        if result.returncode and "no such container" not in result.stderr.lower():
            result.check_returncode()
        return cid

    def _stop(self):
        proc = self.proc

        def signal_group(sig, fallback):
            # boot() starts a private session, including any wrapper's children.
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                fallback()

        if proc.poll() is None:
            signal_group(signal.SIGTERM, proc.terminate)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                signal_group(signal.SIGKILL, proc.kill)
                proc.wait(timeout=2)
        for stream in (proc.stdin, proc.stdout):
            if stream:
                stream.close()
        return proc.pid

    def cleanup(self):
        cleaned, errors = [], []

        def attempt(kind, action):
            try:
                resource = action()
                if resource is not None:
                    cleaned.append({kind: resource})
            except (Exception, KeyboardInterrupt) as exc:
                errors.append(f"{kind}: {type(exc).__name__}: {exc}")

        if self.proc:
            if self.cidfile and (self.cidfile.exists() or self.proc.poll() is None):
                attempt("container", self._remove_container)
            attempt("pid", self._stop)
        if self.directory:
            attempt("directory", lambda: shutil.rmtree(self.directory) or str(self.directory))
        return {"status": "fail" if errors else "pass", "cleaned": cleaned, "errors": errors}


def _timeout(*_):
    raise TimeoutError("Step timed out")


def _interrupt(*_):
    raise KeyboardInterrupt("SIGTERM")


def verify(args):
    run = Run(uuid.uuid4().hex)
    steps = {name: {"name": name, "status": "skip", "detail": "Previous step failed"}
             for name in STEPS}
    report = {"board": args.board, "started_at": _now(), "run_id": run.run_id,
              "steps": list(steps.values()), "artifacts": {}}
    previous = signal.signal(signal.SIGALRM, _timeout)
    previous_term = signal.signal(signal.SIGTERM, _interrupt)
    try:
        for name, step in steps.items():
            if name == "cleanup":
                break
            # Subprocess steps manage their own deadlines so they can reap
            # their children even after the timeout has expired.
            if name in ("config_validate", "config_doctor", "artifacts", "port_and_instance_check"):
                signal.setitimer(signal.ITIMER_REAL, args.timeout)
            if name == "config_validate":
                cfg = _public_config(args.repo_root.resolve(), args.board)
                _validate(cfg, step)
            elif name == "config_doctor":
                _doctor(cfg, args, step)
            elif name == "build":
                if args.skip_build:
                    step["detail"] = "--skip-build: retesting existing artifacts only"
                    continue
                # Do not overwrite images of a live VM. Check again immediately
                # before launching, since a build can take several minutes.
                instance = vm_status(cfg)
                if instance["running"] or instance.get("stub_pid"):
                    step["detail"] = "Refusing to rebuild a running board"
                    step = steps["port_and_instance_check"]
                    step["instance"] = instance
                    raise RuntimeError("Existing board instance is running")
                _run_build(cfg, args.timeout)
            elif name == "artifacts":
                isolated = run.workspace(cfg)
                cmd = _artifacts(isolated, report["artifacts"], args.docker)
                step["verified"] = list(report["artifacts"])
            elif name == "port_and_instance_check":
                _preflight(cfg, step)
            elif name == "boot_and_shell":
                run.boot(isolated, cmd, args, step)
            elif name == "gdb_probe":
                _probe(cfg, args, step, run.proc)
            signal.setitimer(signal.ITIMER_REAL, 0)
            step.update(status="pass", detail="Completed")
    except (Exception, KeyboardInterrupt) as exc:
        step.update(status="fail", detail=f"{type(exc).__name__}: {exc}")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        cleanup = report["cleanup"] = run.cleanup()
        signal.signal(signal.SIGTERM, previous_term)
        steps["cleanup"].update(cleanup, detail=", ".join(cleanup["errors"]) or "Cleanup completed")

    incomplete = {name for name, step in steps.items() if step["status"] != "pass"}
    ok = not incomplete or (args.skip_build and incomplete == {"build"}
                            and steps["build"]["status"] == "skip")
    report.update(ok=ok, full_signoff=not incomplete, exit_code=0 if ok else 1, finished_at=_now())
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", choices=BOARDS, required=True)
    parser.add_argument("--repo-root", type=Path, default=HERE.parent if HERE.name == "scripts" else Path.cwd())
    parser.add_argument("--docker", action="store_true", help="run QEMU in Docker")
    parser.add_argument("--skip-build", action="store_true", help="retest only, no full signoff")
    parser.add_argument("--timeout", type=float, default=120, help="seconds per step (default 120)")
    parser.add_argument("--gdb-binary", help="host GDB executable")
    parser.add_argument("--json", action="store_true", help="print JSON on stdout")
    parser.add_argument("--output", type=Path, help="write the JSON report to this file")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    report = verify(args)
    if args.output:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            report.update(ok=False, full_signoff=False, exit_code=1, output_error=str(exc))
            print(exc, file=sys.stderr)
    if args.json:
        print(json.dumps(report))
    else:
        for step in report["steps"]:
            print(f"{step['name']}: {step['status']} ({step['detail']})")
        print(f"ok={report['ok']} full_signoff={report['full_signoff']}")
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
