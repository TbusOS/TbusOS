from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import socket
import time

import pytest
import yaml

from tbusos.config import WorkspacePaths, load_board_config
from tbusos.run import (
    GuestShellSession, PeripheralStubServer, QMPClient, build_docker_qemu_cmd, build_qemu_cmd,
)

from .test_config_clean import make_repo


def qemu_values(command, option):
    return [value for flag, value in zip(command, command[1:]) if flag == option]


def test_qemu_virt_headless_foreground_and_gui(tmp_path):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    cfg.paths.out_rootfs_dir.mkdir(parents=True)
    (cfg.paths.out_rootfs_dir / "data.ext4").touch()
    cfg.qemu.vnc_display = ":4"
    serial_log = cfg.paths.runtime_dir / "serial.log"

    headless = build_qemu_cmd(cfg)
    assert qemu_values(headless, "-M") == ["virt,highmem=off"]
    assert qemu_values(headless, "-kernel") == [str(cfg.paths.out_kernel_dir / "zImage")]
    assert qemu_values(headless, "-initrd") == [str(cfg.paths.out_rootfs_dir / "initramfs.cpio.gz")]
    assert qemu_values(headless, "-display") == ["none"]
    assert qemu_values(headless, "-serial") == [f"file:{serial_log}"]
    assert qemu_values(headless, "-netdev") == [
        "user,id=net0,hostfwd=tcp:127.0.0.1:2345-:2345,"
        "hostfwd=tcp:127.0.0.1:2323-:2323,hostfwd=tcp:127.0.0.1:2222-:22",
    ]
    assert qemu_values(headless, "-fsdev") == [
        f"local,id=hostshare,path={cfg.paths.shared_dir},security_model=none",
    ]
    assert {
        "virtio-9p-device,fsdev=hostshare,mount_tag=hostshare",
        "virtio-serial-device", "virtconsole,chardev=gsh", "virtio-blk-device,drive=data",
    } <= set(qemu_values(headless, "-device"))

    chardev, = qemu_values(headless, "-chardev")
    assert chardev.startswith("socket,id=gsh,path=") and chardev.endswith(",server=on,wait=off")
    shell_path = chardev.split("path=", 1)[1].split(",", 1)[0]
    assert cfg.repo_root / shell_path == cfg.paths.runtime_dir / "shell.sock"
    qmp, = qemu_values(headless, "-qmp")
    assert qmp.startswith("unix:") and qmp.endswith(",server=on,wait=off")
    qmp_path = qmp.split(":", 1)[1].split(",", 1)[0]
    assert cfg.repo_root / qmp_path == cfg.paths.runtime_dir / "qmp.sock"

    foreground = build_qemu_cmd(cfg, background=False, gdb_wait=True)
    assert qemu_values(foreground, "-display") == ["none"]
    assert f"stdio,id=ser0,mux=off,logfile={serial_log}" in qemu_values(foreground, "-chardev")
    assert qemu_values(foreground, "-serial") == ["chardev:ser0"]
    assert {"-s", "-S"} <= set(foreground)
    assert "-s" not in headless and "-S" not in headless

    gui = build_qemu_cmd(cfg, gui=True)
    assert qemu_values(gui, "-vnc") == [":4"]
    assert qemu_values(gui, "-serial") == [f"file:{serial_log}"]
    assert {"virtio-gpu-device", "virtio-keyboard-device", "virtio-tablet-device"} <= set(
        qemu_values(gui, "-device")
    )
    for command in (headless, foreground, gui):
        assert "-nographic" not in command

    with pytest.raises(ValueError, match="display"):
        build_qemu_cmd(cfg, background=False, extra_args=["-nographic"])


@pytest.mark.parametrize("width,height,expected_gpu", [
    (None, None, "virtio-gpu-device"),
    (480, 800, "virtio-gpu-device,xres=480,yres=800"),
])
def test_qemu_gui_resolution_on_host_and_in_docker(tmp_path, width, height, expected_gpu):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    cfg.qemu.display_width = width
    cfg.qemu.display_height = height

    native = build_qemu_cmd(cfg, gui=True)
    docker = build_docker_qemu_cmd(cfg, native)
    for command in (native, docker):
        gpu_devices = [device for device in qemu_values(command, "-device")
                       if device.split(",", 1)[0] == "virtio-gpu-device"]
        assert gpu_devices == [expected_gpu]


@pytest.mark.parametrize("relative_sockets", [False, True], ids=["absolute-sockets", "relative-sockets"])
def test_qemu_full_boot_bridges_on_host_and_in_docker(tmp_path, relative_sockets):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    # Command generation needs no files at these paths. Control the Unix socket path length.
    cfg.repo_root = tmp_path / ("long-workspace-" * 8) if relative_sockets else Path("/sample-workspace")
    cfg.paths = WorkspacePaths.for_board(cfg.repo_root, cfg.name)
    cfg.qemu.full_cmdline = "console=ttyAMA0 rdinit=/startup/init"
    cfg.qemu.mtd_cmdline = "console=ttyAMA0 root=/dev/mtdblock0"
    cfg.qemu.serial_bridges = [
        {"id": "aux_console", "socket": "console.sock"},
        {"id": "aux_port", "socket": "port.sock", "port_name": "example.port"},
    ]

    native = build_qemu_cmd(cfg, boot_mode="full")
    assert qemu_values(native, "-append") == [cfg.qemu.full_cmdline]
    assert qemu_values(build_qemu_cmd(cfg), "-append") == [cfg.qemu.cmdline]
    assert qemu_values(build_qemu_cmd(cfg, boot_mode="mtd"), "-append") == [cfg.qemu.mtd_cmdline]
    docker = build_docker_qemu_cmd(cfg, native)
    assert qemu_values(docker, "-append") == [cfg.qemu.full_cmdline]
    assert f"{cfg.repo_root}:/workspace" in qemu_values(docker, "-v")
    assert qemu_values(docker, "-w") == ["/workspace"]

    runtime = cfg.paths.runtime_dir.relative_to(cfg.repo_root)
    mocks = cfg.paths.mocks_runtime_dir.relative_to(cfg.repo_root)
    for command, root in ((native, cfg.repo_root), (docker, Path("/workspace"))):
        socket_root = Path(".") if relative_sockets else root
        assert set(qemu_values(command, "-chardev")) == {
            f"socket,id=gsh,path={socket_root / runtime / 'shell.sock'},server=on,wait=off",
            f"socket,id=aux_console,path={socket_root / mocks / 'console.sock'},reconnect=1",
            f"socket,id=aux_port,path={socket_root / mocks / 'port.sock'},reconnect=1",
        }
        devices = qemu_values(command, "-device")
        assert devices.count("virtio-serial-device") == 1
        assert {
            "virtconsole,chardev=gsh",
            "virtconsole,chardev=aux_console",
            "virtserialport,chardev=aux_port,name=example.port",
        } <= set(devices)


def test_qemu_vexpress_legacy_network_and_device_tree(tmp_path):
    cfg = load_board_config("vexpress-a9", make_repo(tmp_path))
    cfg.paths.out_kernel_dir.mkdir(parents=True)
    dtb = cfg.paths.out_kernel_dir / "vexpress-v2p-ca9.dtb"
    dtb.touch()
    cfg.paths.out_rootfs_dir.mkdir(parents=True)
    image = cfg.paths.out_rootfs_dir / "data.ext4"
    image.touch()

    command = build_qemu_cmd(cfg, background=False)
    assert qemu_values(command, "-M") == ["vexpress-a9"]
    assert qemu_values(command, "-dtb") == [str(dtb)]
    assert qemu_values(command, "-sd") == [str(image)]
    assert qemu_values(command, "-nic") == [
        "user,model=lan9118,hostfwd=tcp:127.0.0.1:2345-:2345,"
        "hostfwd=tcp:127.0.0.1:2323-:2323,hostfwd=tcp:127.0.0.1:2222-:22",
    ]
    assert not qemu_values(command, "-fsdev")
    assert "virtio-serial-device" not in qemu_values(command, "-device")
    assert qemu_values(command, "-display") == ["none"]
    assert qemu_values(command, "-qmp")
    assert "-nographic" not in command


@contextmanager
def unix_address(path):
    if len(os.fsencode(path)) < 108:
        yield str(path)
    else:
        # Preserve pytest's temporary directory even when sun_path is too short.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield f"/proc/self/fd/{directory}/{path.name}"
        finally:
            os.close(directory)


@contextmanager
def unix_peer(path, handle_connection):
    """Serve one connection and surface assertions raised by the mock peer."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as listener:
        with unix_address(path) as address:
            listener.bind(address)
        listener.listen()
        listener.settimeout(4)

        def accept():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(4)
                handle_connection(conn)

        with ThreadPoolExecutor(max_workers=1) as workers:
            peer = workers.submit(accept)
            yield
            peer.result(timeout=5)


def test_peripheral_stub_on_unix_and_ephemeral_tcp(tmp_path):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    mocks = tmp_path / "mocks.yaml"
    mocks.write_text(yaml.safe_dump({"endpoints": [
        {
            "name": "serial", "transport": "unix",
            "rules": [{"name": "checksum", "match_hex": "A5 5A", "reply_lrc_hex": "A5 02 FF"}],
        },
        {
            "name": "service", "transport": "tcp", "host": "127.0.0.1", "port": 0,
            "rules": [
                {"name": "delayed", "match_text": "ping", "reply_text": "pong", "delay_ms": 90},
                {"name": "disconnect", "match_text": "quit", "reply_text": "bye", "disconnect": True},
            ],
        },
    ]}), encoding="utf-8")

    server = PeripheralStubServer(cfg, mocks_path=mocks)
    endpoint = cfg.paths.mocks_runtime_dir / "serial.sock"
    expected_reply = bytes([0xA5, 0x02, 0xFF, 0xA5 ^ 0x02 ^ 0xFF])
    try:
        server.start()
        with socket.socket(socket.AF_UNIX) as conn, unix_address(endpoint) as address:
            conn.settimeout(2)
            conn.connect(address)
            conn.sendall(bytes.fromhex("A5"))
            conn.sendall(bytes.fromhex("5A"))
            with conn.makefile("rb") as stream:
                assert stream.read(len(expected_reply)) == expected_reply

        # Binding port 0 lets the kernel pick a port without a reservation race.
        address = server._listeners[1].getsockname()
        assert address[0] == "127.0.0.1" and address[1] > 0
        with socket.create_connection(address, timeout=2) as conn, conn.makefile("rb") as stream:
            start = time.monotonic()
            conn.sendall(b"ping")
            assert stream.read(4) == b"pong"
            assert time.monotonic() - start >= 0.085
            conn.sendall(b"quit")
            assert stream.read(3) == b"bye"
            assert stream.read(1) == b""
    finally:
        server.stop()

    assert not endpoint.exists()
    log = cfg.paths.mocks_runtime_dir / "stub.log"
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert all(entry["time"] > 0 for entry in entries)
    assert [(e["endpoint"], e["rule"], e["hex"]) for e in entries if e["direction"] == "tx"] == [
        ("serial", "checksum", expected_reply.hex()),
        ("service", "delayed", b"pong".hex()),
        ("service", "disconnect", b"bye".hex()),
    ]
    for name, expected in (("serial", "a55a"), ("service", b"pingquit".hex())):
        assert "".join(e["hex"] for e in entries if e["endpoint"] == name and e["direction"] == "rx") == expected


def test_qmp_session_negotiation_status_keys_and_screendump(tmp_path):
    path = tmp_path / "qmp.sock"
    screen = tmp_path / "screen.ppm"
    image = b"P6\n1 1\n255\n\xff\x00\x00"

    def handle(conn):
        with conn.makefile("rwb") as stream:
            def send(payload):
                stream.write(json.dumps(payload).encode("utf-8") + b"\r\n")
                stream.flush()

            send({"QMP": {"version": {"qemu": {"major": 8, "minor": 0, "micro": 0}}, "capabilities": []}})
            exchanges = [
                ("qmp_capabilities", None, {}),
                ("query-status", None, {"status": "running", "running": True}),
                ("send-key", {"keys": [{"type": "qcode", "data": "ctrl"},
                                       {"type": "qcode", "data": "a"}]}, {}),
                ("screendump", {"filename": str(screen)}, {}),
            ]
            ids = set()
            for name, args, result in exchanges:
                request = json.loads(stream.readline())
                assert request["execute"] == name
                assert request.get("arguments") == args
                assert request["id"] not in ids
                ids.add(request["id"])
                if name == "screendump":
                    Path(request["arguments"]["filename"]).write_bytes(image)
                send({"event": "MOCK_ASYNC_EVENT"})
                send({"id": request["id"], "return": result})
            assert stream.read(1) == b""

    with unix_peer(path, handle), QMPClient(path, timeout=2) as client:
        assert client.query_status() == {"status": "running", "running": True}
        assert client.send_key(["ctrl", "a"]) == {}
        assert client.screendump(screen) == screen
        assert screen.read_bytes() == image


def read_shell_command(stream):
    parts = []
    line = stream.readline()
    assert line, "Shell connection closed while waiting for a command"
    while line.endswith(b"\\\n"):
        parts.append(line[:-2])
        line = stream.readline()
    parts.append(line.rstrip(b"\n"))
    argv = shlex.split(b"".join(parts).decode("utf-8"))
    assert argv[:2] == ["sh", "-c"] and len(argv) == 3
    return argv[2]


def shell_reply(conn, script, output, code):
    begin = re.search(r"__TBUSOS_BEGIN_([0-9a-f]+)__", script)
    assert begin
    done = f"__TBUSOS_DONE_{begin[1]}__"
    assert done in script
    reply = f"guest prompt\r\n{begin[0]}\r\n{output}\r\n{done}:{code}\r\n".encode("utf-8")
    conn.sendall(reply[:25])
    conn.sendall(reply[25:])


def test_guest_shell_reuses_connection_and_parses_background_pid(tmp_path):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    background_logs = []

    def handle(conn):
        with conn.makefile("rb") as stream:
            script = read_shell_command(stream)
            assert "exit 7" in script
            shell_reply(conn, script, "first\r\nsecond", 7)

            script = read_shell_command(stream)
            assert "printf next" in script
            shell_reply(conn, script, "next", 0)

            script = read_shell_command(stream)
            assert "nohup sh -c" in script and "sleep 5" in script and "echo $!" in script
            match = re.search(r">(/tmp/[^ ]+\.log) 2>&1 </dev/null &", script)
            assert match
            background_logs.append(match[1])
            shell_reply(conn, script, "4321", 0)
            assert stream.read(1) == b"\x03"
            assert stream.read(1) == b""

    session = GuestShellSession(cfg, allow_telnet=False, timeout=2)
    with unix_peer(cfg.paths.runtime_dir / "shell.sock", handle):
        try:
            assert session.exec("printf 'first\\nsecond'; exit 7") == {"output": "first\nsecond", "exit_code": 7}
            assert session.exec("printf next") == {"output": "next", "exit_code": 0}
            result = session.exec("sleep 5", background=True)
            assert result == {"output": "4321", "exit_code": 0, "pid": 4321, "log_path": background_logs[0]}
            session.send_ctrl_c()
        finally:
            session.close()


def test_guest_shell_timeout_interrupts_unresponsive_command(tmp_path):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))

    def handle(conn):
        with conn.makefile("rb") as stream:
            assert "sleep 99" in read_shell_command(stream)
            assert stream.read(1) == b"\x03"
            assert stream.read(1) == b""

    session = GuestShellSession(cfg, allow_telnet=False, timeout=2)
    with unix_peer(cfg.paths.runtime_dir / "shell.sock", handle):
        try:
            with pytest.raises(TimeoutError, match="guest command"):
                session.exec("sleep 99", timeout=0.1)
        finally:
            session.close()


@contextmanager
def tcp_stub(tmp_path, rules, **framing):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    endpoint = {
        "name": "test", "transport": "tcp", "port": 0, "rules": rules,
        "framing": {"mode": "length_prefix", **framing},
    }
    cfg.mocks_path.write_text(yaml.safe_dump({"endpoints": [endpoint]}))
    server = PeripheralStubServer(cfg)
    server.start()
    try:
        yield server, server._listeners[0].getsockname()
    finally:
        server.stop()


def entries(server, direction):
    path = server.runtime / "stub.log"
    if not path.exists():
        return []
    with server._log_lock:
        records = [json.loads(line) for line in path.read_text().splitlines()]
    return [r for r in records if r["direction"] == direction]


def wait_for_entry(server, direction, count=1):
    deadline = time.monotonic() + 2
    while len(entries(server, direction)) < count:
        assert time.monotonic() < deadline, direction
        time.sleep(0.005)


def test_raw_precedence_and_truncation(tmp_path):
    rules = [
        {"default": True, "reply_text": "d"},
        {"match_regex": "^p", "reply_hex": "72", "reply_text": "ignored"},
        {"match_hex": "7069", "match_text": "p", "match_regex": "^x", "default": True,
         "reply_lrc_hex": "41", "reply_hex": "ff", "reply_text": "ignored", "partial_bytes": 1},
    ]
    with tcp_stub(tmp_path, rules, mode="raw") as (server, address):
        with socket.create_connection(address, 2) as conn:
            conn.sendall(b"p")
            wait_for_entry(server, "rx")
            conn.sendall(b"i")
            assert conn.recv(1) == b"A"
            for data, expected in [(b"po", b"r"), (b"x", b"A"), (b"?", b"d")]:
                conn.sendall(data)
                assert conn.recv(1) == expected


@pytest.mark.parametrize("width", [2, 4])
@pytest.mark.parametrize("order", ["big", "little"])
@pytest.mark.parametrize("include", [True, False])
def test_split_and_coalesced_frames(tmp_path, width, order, include):
    def frame(payload):
        return (len(payload) + width * include).to_bytes(width, order) + payload

    rules = [
        {"match_prefix_hex": "a5", "match_bytes": [{"offset": 2, "hex": "00 ff"}],
         "reply_template_hex": "06 {req[1]} {req[2:4]} {lrc}"},
        {"default": True, "reply_empty_frame": True},
    ]
    options = dict(header_bytes=width, endian=order, includes_header=include)
    payloads = [b"\xa5\x01\x00\xff", b"\xa5", b"x\x01\x00\xff", b""]
    wire = b"".join(map(frame, payloads))
    expected = frame(b"\x06\x01\x00\xff\xf8") + frame(b"") * 3
    with tcp_stub(tmp_path, rules, **options) as (server, address):
        with socket.create_connection(address, 2) as conn, conn.makefile("rb") as stream:
            conn.sendall(wire[:1])
            wait_for_entry(server, "rx")
            conn.sendall(wire[1:width + 1])
            wait_for_entry(server, "rx", 2)
            assert not entries(server, "frame_rx")
            conn.sendall(wire[width + 1:])
            assert stream.read(len(expected)) == expected
    assert [e["hex"] for e in entries(server, "frame_rx")] == [p.hex() for p in payloads]
    assert "".join(e["hex"] for e in entries(server, "rx")) == wire.hex()
    assert "".join(e["hex"] for e in entries(server, "tx")) == expected.hex()


@pytest.mark.parametrize("wire,reason", [
    (b"\0", "truncated_frame"), (b"\0\x04a", "truncated_frame"),
    (b"\0\x01", "invalid_frame_length"), (b"\0\x06", "frame_too_large"),
])
def test_frame_error_then_reconnect(tmp_path, wire, reason):
    with tcp_stub(tmp_path, [{"default": True, "reply_text": "OK"}],
                  includes_header=True, max_frame_bytes=3) as (server, address):
        with socket.create_connection(address, 2) as conn:
            conn.sendall(wire)
            if reason == "truncated_frame":
                conn.shutdown(socket.SHUT_WR)
            assert conn.recv(1) == b""
        with socket.create_connection(address, 2) as conn, conn.makefile("rb") as stream:
            conn.sendall(b"\0\x05abc")
            assert stream.read(4) == b"\0\x04OK"
    assert [e["reason"] for e in entries(server, "error")] == [reason]


@pytest.mark.parametrize("disconnect", [False, True])
def test_template_failure_then_next_request(tmp_path, disconnect):
    rules = [
        {"match_text": "X", "reply_template_hex": "ff {req[1]} {req[2]}", "disconnect": disconnect},
        {"match_text": "Y", "reply_template_hex": "{req[0:2]}"},
        {"match_text": "Z", "reply_template_hex": "ff {req[0]} {lrc}"},
        {"default": True, "reply_text": "OK", "disconnect": True},
    ]
    with tcp_stub(tmp_path, rules, max_frame_bytes=2) as (server, address):
        with socket.create_connection(address, 2) as conn, conn.makefile("rb") as stream:
            conn.sendall(b"\0\1X\0\1Y\0\1Z\0\1B\0\1C")
            assert stream.read() == (b"" if disconnect else b"\0\2OK")
        with socket.create_connection(address, 2) as conn, conn.makefile("rb") as stream:
            conn.sendall(b"\0\1B")
            assert stream.read() == b"\0\2OK"
    frames = b"XB" if disconnect else b"XYZBB"
    assert [e["hex"] for e in entries(server, "frame_rx")] == ["%02x" % b for b in frames]
    reasons = ["template_out_of_range"] if disconnect else ["template_out_of_range"] * 2 + ["reply_too_large"]
    assert [e["reason"] for e in entries(server, "error")] == reasons


def test_chunked_raw_reply_and_partial_wire_bytes(tmp_path):
    rules = [
        {"match_text": "A"},
        {"match_text": "B", "reply_text": "abc", "partial_bytes": 3},
        {"match_text": "C", "reply_hex": "1234", "raw_reply": True},
        {"match_text": "D", "reply_text": "de", "reply_chunk_bytes": 2,
         "reply_chunk_delay_ms": 100, "disconnect": True},
    ]
    with tcp_stub(tmp_path, rules) as (_, address):
        with socket.create_connection(address, 2) as conn, conn.makefile("rb") as stream:
            start = time.monotonic()
            conn.sendall(b"\0\1A\0\1B\0\1C\0\1D\0\1A")
            assert stream.read(7) == b"\0\3a\x12\x34\0\2"
            assert stream.read() == b"de"
            assert time.monotonic() - start >= 0.09


@pytest.mark.parametrize("stop", [False, True])
def test_aborted_chunk_drops_remaining_frames(tmp_path, stop):
    rules = [{"default": True, "reply_text": "long", "reply_chunk_bytes": 2,
              "reply_chunk_delay_ms": 5000 if stop else 150}]
    with tcp_stub(tmp_path, rules) as (server, address):
        with socket.create_connection(address, 2) as conn:
            conn.sendall(b"\0\1A\0\1B")
            assert conn.recv(2, socket.MSG_WAITALL) == b"\0\4"
            if stop:
                server.stop()
        wait_for_entry(server, "tx_aborted")
    aborted, = entries(server, "tx_aborted")
    assert aborted["hex"] == "0004" and aborted["stage"]
    assert [e["hex"] for e in entries(server, "frame_rx")] == ["41"]
    assert not entries(server, "tx")


def test_framed_connection_limit_and_idle_recovery(tmp_path):
    with tcp_stub(tmp_path, [{"default": True, "reply_empty_frame": True}],
                  max_connections=1, idle_timeout_ms=300) as (server, address):
        with socket.create_connection(address, 2) as conn:
            conn.sendall(b"\0")
            wait_for_entry(server, "rx")
            with socket.create_connection(address, 2) as extra:
                assert extra.recv(1) == b""
            assert conn.recv(1) == b""
        with socket.create_connection(address, 2) as fresh:
            fresh.sendall(b"\0\0")
            assert fresh.recv(2, socket.MSG_WAITALL) == b"\0\0"


@pytest.mark.parametrize("width,include,size", [(2, False, 65535), (2, True, 65533), (4, True, 65536)])
def test_frame_capacity_round_trip(tmp_path, width, include, size):
    options = {"header_bytes": width, "includes_header": include}
    if width == 4:
        options["max_frame_bytes"] = 16777216
    rules = [{"match_bytes": [{"offset": size - 1, "hex": "ff"}],
              "reply_template_hex": "{req[0:%d]}" % size}]
    wire = (size + width * include).to_bytes(width, "big") + b"\xff" * size
    with tcp_stub(tmp_path, rules, **options) as (_, address):
        with socket.create_connection(address, 2) as conn, conn.makefile("rb") as stream:
            conn.sendall(wire)
            assert stream.read(len(wire)) == wire


def test_demo_framed_socket_and_independent_buffers(tmp_path):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    data = yaml.safe_load(cfg.mocks_path.read_text())
    # Leave the public fixed TCP port free during tests.
    data["endpoints"] = [ep for ep in data["endpoints"] if ep["name"] == "framed-rpc"]
    cfg.mocks_path.write_text(yaml.safe_dump(data))
    server = PeripheralStubServer(cfg)
    path = server.runtime / "framed-rpc.sock"
    server.start()
    try:
        with unix_address(path) as address, socket.socket(socket.AF_UNIX) as first:
            first.settimeout(2)
            first.connect(address)
            first.sendall(bytes.fromhex("00 03 a5"))
            wait_for_entry(server, "rx")
            with socket.socket(socket.AF_UNIX) as second:
                second.settimeout(2)
                second.connect(address)
                second.sendall(bytes.fromhex("00 03 a5 10 01"))
                with second.makefile("rb") as stream:
                    assert stream.read(6) == bytes.fromhex("00 04 06 10 01 17")
            first.sendall(bytes.fromhex("20 01"))
            with first.makefile("rb") as stream:
                assert stream.read(6) == bytes.fromhex("00 04 06 20 01 27")
    finally:
        server.stop()
    assert not path.exists()


def test_unfragmented_short_write_then_error(tmp_path):
    class BrokenPeer:
        submitted = b""

        def send(self, data):
            if self.submitted:
                raise BrokenPipeError
            self.submitted = bytes(data[:3])
            return len(self.submitted)

    rules = [{"default": True, "reply_text": "abc"}]
    with tcp_stub(tmp_path, rules) as (server, _):
        peer = BrokenPeer()
        assert not server._consume_frames(peer, server.endpoints[0], bytearray(b"\0\1A\0\1B"))
    aborted, = entries(server, "tx_aborted")
    assert aborted["stage"] == "send"
    assert aborted["hex"] == peer.submitted.hex() == "000361"
    assert [e["hex"] for e in entries(server, "frame_rx")] == ["41"]
    assert not entries(server, "tx")
