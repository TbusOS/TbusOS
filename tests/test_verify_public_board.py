"""Offline CLI tests. Only the temporary bin directory is on the child's PATH."""

import hashlib
import json
import os
from pathlib import Path
import random
import signal
import socket
import subprocess
import sys
from unittest.mock import Mock, call

import pytest
import yaml

from scripts import verify_public_board as verify
from tbusos.config import load_board_config


SCRIPT = Path(verify.__file__).resolve()
DEMO, VEXPRESS = "demo-armv7", "vexpress-a9"
DTB = "vexpress-v2p-ca9.dtb"
NAMES = ["config_validate", "config_doctor", "build", "artifacts", "port_and_instance_check",
         "boot_and_shell", "gdb_probe", "cleanup"]


MAKE = """
import sys
from pathlib import Path
print("build stdout must stay out of JSON")
out = Path(next(s[2:] for s in sys.argv if s.startswith("O=")))
boot = out / "arch/arm/boot"
(boot / "dts").mkdir(parents=True, exist_ok=True)
(boot / "zImage").write_bytes(b"zImage")
(out / "vmlinux").write_bytes(b"vmlinux")
(boot / "dts/vexpress-v2p-ca9.dtb").write_bytes(b"dtb")
"""

QEMU = r'''
import os, re, signal, socket, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
mode = os.environ.get("MODE")
Path("pid").write_text(str(os.getpid()))
assert "-S" not in args and ("-s" in args or "tcp:127.0.0.1:1234" in args)
assert Path(args[args.index("-kernel")+1]).read_bytes() == b"zImage"
assert Path(args[args.index("-initrd")+1]).read_bytes() == b"initramfs"
qmp = socket.socket(socket.AF_UNIX)
qmp.bind(args[args.index("-qmp")+1].split(",")[0][5:])
if mode == "wrapper":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    Path("child.pid").write_text(str(child.pid))

    def reap(*_):
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            # Keep a failed regression from leaking the test process.
            child.kill()
            child.wait()
        Path("child.status").write_text(str(child.returncode))
        sys.exit(0)

    signal.signal(signal.SIGTERM, reap)
if "vexpress-a9" in args:
    assert args[args.index("-serial")+1] == "chardev:ser0"
    assert Path(args[args.index("-dtb")+1]).read_bytes() == b"dtb"
    assert Path(args[args.index("-sd")+1]).read_bytes() == b"data"
    source, dest = sys.stdin.buffer, sys.stdout.buffer
    time.sleep(0.05)
    print("TBUSOS_READY", flush=True)
else:
    assert "data.ext4" in args[args.index("-drive")+1]
    listener = socket.socket(socket.AF_UNIX)
    path = next(s.split("path=")[1].split(",")[0] for s in args if "id=gsh," in s)
    assert path.endswith("/shell.sock")
    listener.bind(path)
    listener.listen()
    conn, _ = listener.accept()
    source = dest = conn.makefile("rwb", buffering=0)
for line in source:
    Path("guest-command").write_bytes(line)
    dest.write(line)
    dest.flush()
    if mode in ("interrupt", "terminate"):
        os.kill(os.getppid(), signal.SIGINT if mode == "interrupt" else signal.SIGTERM)
    if mode in ("timeout", "interrupt", "terminate"):
        time.sleep(30)
    # Execute the actual guest command, including GuestShellSession framing.
    reply = subprocess.check_output(["/bin/sh", "-c", line.decode()])
    if mode == "bad_rc":
        reply = re.sub(rb"([:=])0\n$", rb"\g<1>7\n", reply)
    if mode == "bad_marker":
        reply = re.sub(rb"TBUSOS_[0-9a-f]{32}", b"wrong", reply)
    dest.write(reply)
    dest.flush()
if mode != "early_exit":
    signal.pause()
'''

GDB = r'''
import os, sys
connected = symbols = False
for line in sys.stdin:
    if line.startswith("-gdb-exit"):
        break
    token, cmd = line.strip().split("-", 1)
    if cmd.startswith("file-exec-and-symbols ") and cmd.endswith('/kernel/vmlinux"'):
        symbols = True
        reply = "done"
    elif symbols and cmd == "target-select remote 127.0.0.1:1234":
        connected = True
        reply = "connected"
    elif connected and cmd == "stack-list-frames 0 0":
        reply = 'done,stack=[frame={level="0",addr="0xc0011234",func="cpu_idle"}]'
        if os.environ.get("MODE") == "no_frame":
            reply = "done,stack=[]"
    else:
        reply = 'error,msg="unexpected command"'
    print(token + "^" + reply, flush=True)
'''

DOCKER = r'''
import os, sys
from pathlib import Path
args = sys.argv[1:]
cid = "a" * 64
mode = os.environ.get("MODE")
if args[0] == "rm":
    assert args == ["rm", "-f", cid]
    Path("removed").write_text(cid)
    if mode == "auto_removed":
        print("Error response from daemon: No Such Container: " + cid, file=sys.stderr)
        sys.exit(1)
    sys.exit(1 if mode in ("cleanup_error", "bad_rc") else 0)
if mode in ("auto_removed", "empty_cid", "invalid_cid"):
    assert "--rm" in args
    Path(args[args.index("--cidfile")+1]).write_text(
        {"auto_removed": cid, "empty_cid": "", "invalid_cid": "bad"}[mode])
    sys.exit(125)
assert "-i" in args and "-t" not in args
assert "127.0.0.1:1234:1234" in args
Path(args[args.index("--cidfile")+1]).write_text(cid)
qemu = args[args.index("tbusos:latest")+1:]
os.execvp(qemu[0], [s.replace("/workspace/", str(Path.cwd()) + "/") for s in qemu])
'''


def executable(path, body):
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o700)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "APPDATA", "TMPDIR"):
        monkeypatch.setenv(key, str(tmp_path))
    tools = tmp_path / "bin"
    tools.mkdir()
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.delenv("MODE", raising=False)
    (tools / "sh").symlink_to("/bin/sh")
    for tool in ("arm-linux-gnueabi-gcc", "bison", "flex", "bc", "gzip", "mke2fs"):
        executable(tools / tool, "")
    executable(tools / "make", MAKE)
    executable(tools / "qemu-system-arm", QEMU)
    executable(tools / "gdb-multiarch", GDB)
    executable(tools / "docker", DOCKER)
    # Keep outbound connections from reclaiming a probe port before QEMU starts.
    try:
        low, high = map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())
    except (OSError, ValueError):
        low, high = 32768, 60999
    candidates = list(range(20000, min(low, 32000))) + list(range(max(high + 1, 61000), 65001))
    random.shuffle(candidates)
    for board in (DEMO, VEXPRESS):
        directory = tmp_path / "boards" / board
        (directory / "linux").mkdir(parents=True)
        (directory / "linux/Makefile").touch()
        (directory / "initrd").write_bytes(b"initramfs")
        (directory / "disk").write_bytes(b"data")
        ports = {}
        for key in ("ssh", "telnet", "gdb"):
            while candidates:
                port = candidates.pop()
                with socket.socket() as sock:
                    try:
                        sock.bind(("127.0.0.1", port))
                    except OSError:
                        continue
                ports[key] = port
                break
            else:
                pytest.fail(f"No free test port outside ephemeral range {low}..{high}")
        config = {
            "name": board, "arch": "arm",
            "kernel": {"source_dir": "linux", "dtb": DTB if board == VEXPRESS else None},
            "rootfs": {"mode": "prebuilt", "prebuilt_initramfs": "initrd", "prebuilt_data_ext4": "disk"},
            "qemu": {"machine": "virt" if board == DEMO else VEXPRESS,
                     "enable_virtio_serial": board == DEMO, "ports": ports},
        }
        (directory / "board.yaml").write_text(yaml.safe_dump(config))
    return tmp_path


def invoke(repo, board=DEMO, *options, mode="", timeout=4):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(repo), "--board", board,
         "--timeout", str(timeout), "--json", *options],
        env=dict(os.environ, MODE=mode), cwd=repo, text=True, capture_output=True, timeout=15,
    )
    assert result.stdout, result.stderr
    report = json.loads(result.stdout)
    assert result.returncode == report["exit_code"] == (0 if report["ok"] else 1)
    assert report["run_id"] and report["started_at"] <= report["finished_at"]
    assert [s["name"] for s in report["steps"]] == NAMES
    assert all(s["detail"] and s["status"] in ("pass", "fail", "skip") for s in report["steps"])
    assert report["full_signoff"] == all(s["status"] == "pass" for s in report["steps"])
    steps = {s["name"]: s for s in report["steps"]}
    assert steps["cleanup"]["status"] == report["cleanup"]["status"]
    if (repo / "pid").exists():
        pid = int((repo / "pid").read_text())
        assert steps["boot_and_shell"]["pid"] == pid
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        for path in steps["boot_and_shell"]["sockets"]:
            assert not Path(path).parent.exists()
        assert {"pid": pid} in report["cleanup"]["cleaned"]
    return report, steps


@pytest.mark.parametrize("board", [DEMO, VEXPRESS])
def test_signoff_and_output(repo, board):
    output = repo / "results/report.json"
    report, steps = invoke(repo, board, "--output", str(output))
    assert json.loads(output.read_text()) == report
    assert report["board"] == board and report["ok"] and report["full_signoff"], steps
    assert steps["config_validate"]["is_local"] is False
    assert steps["config_doctor"]["doctor"]["ok"]
    assert set(report["artifacts"]) == {"vmlinux", "zImage", "initramfs.cpio.gz", "data.ext4"} | (
        {DTB} if board == VEXPRESS else set())
    for name, info in report["artifacts"].items():
        path = Path(info["path"])
        assert path.resolve() == path and path.name == name
        assert info["size_bytes"] == path.stat().st_size > 0
        assert info["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    shell = steps["boot_and_shell"]
    assert shell["channel"] == ("virtio-serial" if board == DEMO else "serial-stdio")
    guest_cmd = (repo / "guest-command").read_text()
    assert shell["marker"] in guest_cmd
    if board == VEXPRESS:
        # Keep UART probe quote-free so small hardware RX FIFOs cannot trap ash in "> ".
        assert "'" not in guest_cmd and '"' not in guest_cmd
    assert shell["marker"] in shell["output"].splitlines() and shell["exit_code"] == 0
    assert steps["gdb_probe"]["frame"]["addr"] == "0xc0011234"
    assert "^connected" in steps["gdb_probe"]["responses"][1]
    assert not report["cleanup"]["errors"]


def test_local_override_rejected_before_parsing(repo):
    override = repo / "boards/local" / DEMO / "board.yaml"
    override.parent.mkdir(parents=True)
    override.write_text("secret: [")
    report, steps = invoke(repo)
    assert not report["ok"] and "local" in steps["config_validate"]["detail"]
    assert "secret" not in str(report)
    assert report["cleanup"]["cleaned"] == [] and not (repo / "out").exists()


@pytest.mark.parametrize("failure", ["config_doctor", "build", "artifacts"])
def test_required_step_failure_stops_before_qemu(repo, failure):
    if failure == "config_doctor":
        (repo / "bin/make").unlink()
    elif failure == "build":
        executable(repo / "bin/make", "raise SystemExit(2)")
    else:
        path = repo / "boards" / DEMO / "board.yaml"
        config = yaml.safe_load(path.read_text())
        config["qemu"]["extra_args"] = ["-kernel", "another-image"]
        path.write_text(yaml.safe_dump(config))
    report, steps = invoke(repo)
    assert not report["ok"] and steps[failure]["status"] == "fail"
    assert steps["boot_and_shell"]["status"] == "skip"
    assert report["cleanup"]["status"] == "pass" and not (repo / "pid").exists()


def prebuilt(repo, board):
    cfg = load_board_config(board, repo)
    for directory, names in [(cfg.paths.out_kernel_dir, ("zImage", "vmlinux", DTB)),
                             (cfg.paths.out_rootfs_dir, ("initramfs.cpio.gz", "data.ext4"))]:
        directory.mkdir(parents=True)
        for name in names:
            data = {"initramfs.cpio.gz": "initramfs", "data.ext4": "data", DTB: "dtb"}.get(name, name)
            (directory / name).write_text(data)
    return cfg


@pytest.mark.parametrize("board,missing", [(DEMO, "vmlinux"), (VEXPRESS, DTB), (DEMO, "zImage")])
def test_artifact_failure(repo, board, missing):
    path = prebuilt(repo, board).paths.out_kernel_dir / missing
    if missing == "zImage":
        path.write_bytes(b"")
    else:
        path.unlink()
    report, steps = invoke(repo, board, "--skip-build")
    assert not report["ok"] and steps["artifacts"]["status"] == "fail"
    assert missing in steps["artifacts"]["detail"]
    assert not (repo / "pid").exists()


def test_skip_build_only_retests(repo):
    prebuilt(repo, DEMO)
    (repo / "bin/make").unlink()
    report, steps = invoke(repo, DEMO, "--skip-build")
    assert steps["build"]["status"] == "skip"
    assert not steps["config_doctor"]["doctor"]["ok"]
    assert report["ok"] and not report["full_signoff"]


@pytest.mark.parametrize("name", ["gdb", "ssh", "telnet", "kernel_gdb"])
def test_port_conflict(repo, name):
    cfg = prebuilt(repo, DEMO)
    port = getattr(cfg.qemu.ports, name, 1234)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", port))
        occupied.listen()
        report, steps = invoke(repo, DEMO, "--skip-build")
        assert not report["ok"] and str(port) in steps["port_and_instance_check"]["detail"]
        assert occupied.getsockname()[1] == port and not (repo / "pid").exists()


@pytest.mark.parametrize("options", [(), ("--skip-build",)])
def test_live_instance_untouched(repo, options):
    runtime = prebuilt(repo, DEMO).paths.runtime_dir
    runtime.mkdir()
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as other:
        try:
            start = Path(f"/proc/{other.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            (runtime / "qemu.pid").write_text(str(other.pid))
            (runtime / "qemu.start").write_text(start)
            (runtime / "shell.sock").write_text("owned by other")
            report, steps = invoke(repo, DEMO, *options)
            assert not report["ok"] and steps["port_and_instance_check"]["status"] == "fail"
            assert other.poll() is None and not (repo / "pid").exists()
            assert (runtime / "shell.sock").read_text() == "owned by other"
            assert (runtime / "qemu.pid").read_text() == str(other.pid)
        finally:
            other.terminate()


@pytest.mark.parametrize("mode", ["no_frame", "missing_gdb"])
def test_probe_requires_valid_target(repo, mode):
    if mode == "missing_gdb":
        (repo / "bin/gdb-multiarch").unlink()
    report, steps = invoke(repo, mode=mode)
    assert steps["boot_and_shell"]["status"] == "pass"
    assert not report["ok"] and steps["gdb_probe"]["status"] == "fail"


@pytest.mark.parametrize("board,mode", [(DEMO, "timeout"), (VEXPRESS, "timeout"),
                                        (DEMO, "interrupt"), (VEXPRESS, "terminate"), (DEMO, "bad_rc"),
                                        (DEMO, "bad_marker"), (VEXPRESS, "bad_rc")])
def test_guest_failure_keeps_cause_and_cleans_up(repo, board, mode):
    prebuilt(repo, board)
    report, steps = invoke(repo, board, "--skip-build", mode=mode, timeout=1)
    assert not report["ok"] and steps["boot_and_shell"]["status"] == "fail"
    cause = {"timeout": "TimeoutError", "interrupt": "KeyboardInterrupt",
             "terminate": "SIGTERM"}.get(mode, "mismatch")
    assert cause in steps["boot_and_shell"]["detail"]
    assert (repo / "guest-command").exists() and report["cleanup"]["status"] == "pass"


def test_guest_process_must_survive_until_probe(repo):
    report, steps = invoke(repo, mode="early_exit")
    assert not report["ok"]
    assert "QEMU exited" in steps["gdb_probe"]["detail"]


def test_cleanup_stops_wrapper_and_child(repo):
    report, steps = invoke(repo, mode="wrapper")
    assert report["ok"] and report["cleanup"]["status"] == "pass"
    child = int((repo / "child.pid").read_text())
    for pid in (steps["boot_and_shell"]["pid"], child):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert int((repo / "child.status").read_text()) == -signal.SIGTERM


@pytest.mark.parametrize("group_missing", [False, True])
def test_stop_escalates_after_timeout(monkeypatch, group_missing):
    run = verify.Run("test")
    proc = run.proc = Mock(pid=123, stdin=None, stdout=None)
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("qemu", 2), -signal.SIGKILL]
    killpg = Mock(side_effect=ProcessLookupError if group_missing else None)
    monkeypatch.setattr(os, "killpg", killpg)
    assert run._stop() == proc.pid
    assert killpg.call_args_list == [call(proc.pid, signal.SIGTERM), call(proc.pid, signal.SIGKILL)]
    assert proc.wait.call_args_list == [call(timeout=2), call(timeout=2)]
    assert proc.terminate.called == proc.kill.called == group_missing


def test_gdb_override(repo):
    binary = repo / "custom-gdb"
    (repo / "bin/gdb-multiarch").rename(binary)
    report, steps = invoke(repo, DEMO, "--gdb-binary", "./custom-gdb")
    assert report["full_signoff"] and steps["gdb_probe"]["binary"] == str(binary)


@pytest.mark.parametrize("mode", ["", "cleanup_error", "bad_rc"])
def test_docker_uses_private_cid(repo, mode):
    report, steps = invoke(repo, VEXPRESS, "--docker", mode=mode)
    if mode == "bad_rc":
        assert "mismatch" in steps["boot_and_shell"]["detail"]
    else:
        assert steps["gdb_probe"]["status"] == "pass"
    assert (repo / "removed").read_text() == "a" * 64
    assert not Path(steps["boot_and_shell"]["cidfile"]).exists()
    assert bool(report["cleanup"]["errors"]) == bool(mode)
    assert report["ok"] == (not mode)


@pytest.mark.parametrize("mode", ["auto_removed", "empty_cid", "invalid_cid"])
def test_docker_early_exit_preserves_boot_failure(repo, mode):
    report, steps = invoke(repo, DEMO, "--docker", mode=mode)
    assert not report["ok"] and "QEMU exited with code 125" in steps["boot_and_shell"]["detail"]
    assert (repo / "removed").exists() == (mode == "auto_removed")
    assert not Path(steps["boot_and_shell"]["cidfile"]).exists()
    if mode == "invalid_cid":
        assert report["cleanup"]["status"] == "fail"
        assert "Invalid Docker container ID" in report["cleanup"]["errors"][0]
    else:
        assert report["cleanup"]["status"] == "pass"
        assert not report["cleanup"]["errors"]
        containers = [item["container"] for item in report["cleanup"]["cleaned"] if "container" in item]
        assert containers == (["a" * 64] if mode == "auto_removed" else [])
