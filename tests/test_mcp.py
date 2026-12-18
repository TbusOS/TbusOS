from io import BytesIO
import json
import os
import subprocess
import sys

import pytest

from tbusos.mcp import TbusOSMcpServer

from .test_config_clean import REPO_ROOT, make_repo
from .test_run_stub import read_shell_command, shell_reply, unix_peer


def request(method, request_id=None, **params):
    result = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        result["id"] = request_id
    if params:
        result["params"] = params
    return result


def tool_call(request_id, name, **arguments):
    return request("tools/call", request_id, name=name, arguments=arguments)


def encode_frame(message, framing):
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    if framing == "line":
        return body + b"\n"
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def decode_frames(wire, framing):
    with BytesIO(wire) as stream:
        while True:
            header = stream.readline()
            if not header:
                break
            if framing == "line":
                assert header.endswith(b"\n")
                yield json.loads(header)
            else:
                name, separator, size = header.partition(b":")
                assert name.lower() == b"content-length" and separator == b":"
                assert stream.readline() == b"\r\n"
                length = int(size)
                body = stream.read(length)
                assert len(body) == length
                yield json.loads(body)


def unpack_tool(reply):
    assert not reply["isError"], reply
    content, = reply["content"]
    assert content["type"] == "text"
    return json.loads(content["text"])


@pytest.mark.parametrize("framing", ["line", "content-length"])
def test_mcp_stdio_tools_persist_shell_until_shutdown(tmp_path, framing):
    root = make_repo(tmp_path)
    socket_path = root / "out/demo-armv7/runtime/shell.sock"

    def handle(conn):
        with conn.makefile("rb") as stream:
            for command, output in (("printf 你好", "你好"), ("printf second", "second")):
                script = read_shell_command(stream)
                assert command in script
                shell_reply(conn, script, output, 0)
            assert stream.read(1) == b""

    requests = [
        request("initialize", "init", protocolVersion="2024-11-05", capabilities={},
                clientInfo={"name": "本地 pytest", "version": "1"}),
        request("notifications/initialized"),
        request("ping", 2),
        request("tools/list", 3),
        tool_call(4, "board_config", action="show"),
        tool_call(5, "debug_analyze", action="strace",
                  strace_text='open("/dev/absent", O_RDWR) = -1 ENOENT (No such file or directory)'),
        tool_call(6, "guest_shell", action="exec", command="printf 你好", timeout=2),
        tool_call(7, "guest_shell", action="exec", command="printf second", timeout=2),
        request("shutdown", 8),
        request("ping", 9),
    ]
    wire = b"".join(encode_frame(message, framing) for message in requests)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    with unix_peer(socket_path, handle):
        process = subprocess.run(
            [sys.executable, "-m", "tbusos", "-b", "demo-armv7", "mcp"],
            cwd=root, env=env, input=wire, capture_output=True, timeout=8,
        )
        assert process.returncode == 0, process.stderr.decode(errors="replace")
        replies = list(decode_frames(process.stdout, framing))

    assert [reply["id"] for reply in replies] == ["init", 2, 3, 4, 5, 6, 7, 8]
    assert all(reply["jsonrpc"] == "2.0" and "error" not in reply for reply in replies)
    init, ping, listed, board, analysis, first, second, shutdown = [reply["result"] for reply in replies]
    assert init["protocolVersion"] == "2024-11-05"
    assert init["serverInfo"]["name"] == "tbusos"
    assert "tools" in init["capabilities"]
    assert ping == shutdown == {}

    tools = listed["tools"]
    assert len(tools) == 6
    assert {tool["name"] for tool in tools} == {
        "vm_control", "guest_shell", "guest_gdb", "vm_ui", "debug_analyze", "board_config",
    }
    assert all(tool["inputSchema"]["type"] == "object" for tool in tools)
    assert unpack_tool(board)["name"] == "demo-armv7"
    assert unpack_tool(analysis)["missing_devices"] == ["/dev/absent"]
    assert unpack_tool(first) == {"ok": True, "exit_code": 0, "output": "你好"}
    assert unpack_tool(second) == {"ok": True, "exit_code": 0, "output": "second"}


def test_mcp_distinguishes_protocol_errors_and_tool_errors(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    monkeypatch.chdir(root)
    messages = [
        request("unknown", 1),
        request("tools/call", 2),
        tool_call(3, "guest_shell", action="exec"),
        request("shutdown", 4),
    ]
    stdin = BytesIO(b"{invalid json}\n" + b"".join(encode_frame(message, "line") for message in messages))
    stdout = BytesIO()
    TbusOSMcpServer(stdin, stdout, board="demo-armv7").serve()

    parse_error, method_error, params_error, tool_error, shutdown = decode_frames(stdout.getvalue(), "line")
    assert parse_error["id"] is None and parse_error["error"]["code"] == -32700
    assert method_error["id"] == 1 and method_error["error"]["code"] == -32601
    assert params_error["id"] == 2 and params_error["error"]["code"] == -32602
    assert tool_error["id"] == 3 and tool_error["result"]["isError"]
    detail = json.loads(tool_error["result"]["content"][0]["text"])
    assert not detail["ok"] and "command is required" in detail["error"]
    assert shutdown == {"jsonrpc": "2.0", "id": 4, "result": {}}


def test_mcp_vm_control_advertises_and_accepts_full_boot(tmp_path, monkeypatch):
    monkeypatch.chdir(make_repo(tmp_path))
    calls = []

    def fake_start(cfg, *, boot_mode, **options):
        calls.append((cfg.name, boot_mode))
        return {"board": cfg.name, "running": True}

    monkeypatch.setattr("tbusos.mcp.start_vm", fake_start)
    server = TbusOSMcpServer(BytesIO(), BytesIO(), board="demo-armv7")
    control = next(tool for tool in server.list_tools() if tool["name"] == "vm_control")
    assert control["inputSchema"]["properties"]["boot_mode"]["enum"] == ["diag", "full", "mtd"]

    reply = server.call_tool("vm_control", {"action": "start", "boot_mode": "full"})
    assert unpack_tool(reply)["running"]
    invalid = server.call_tool("vm_control", {"action": "start", "boot_mode": "unknown"})
    assert invalid["isError"]
    detail = json.loads(invalid["content"][0]["text"])
    assert not detail["ok"] and "Invalid boot_mode" in detail["error"]
    assert calls == [("demo-armv7", "full")]
