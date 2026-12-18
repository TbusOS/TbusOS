import sys

import pytest

from tbusos.config import load_board_config
from tbusos.debug import GdbMiSession, analyze_perf, analyze_strace, build_ai_brief, generate_gdbinits

from .test_config_clean import make_repo


def test_generate_gdbinits(tmp_path):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    cfg.qemu.ports.gdb = 3489
    result = generate_gdbinits(cfg)
    user = cfg.paths.out_debug_dir / "gdbinit.user"
    kernel = cfg.paths.out_debug_dir / "gdbinit.kernel"

    assert result == {"user": str(user), "kernel": str(kernel)}
    user_commands = user.read_text(encoding="utf-8").splitlines()
    assert f"set sysroot {cfg.paths.rootfs_staging_dir}" in user_commands
    assert "target extended-remote 127.0.0.1:3489" in user_commands
    assert "set architecture arm" in user_commands
    kernel_commands = kernel.read_text(encoding="utf-8").splitlines()
    assert f"file {cfg.paths.out_kernel_dir / 'vmlinux'}" in kernel_commands
    assert "target remote 127.0.0.1:1234" in kernel_commands


MOCK_GDB = r"""
import os
from pathlib import Path
import re
import sys

assert sys.argv[1:] == ["--interpreter=mi2", "-nx", "-q"]
transcript = Path("mi.log")
with transcript.open("a", encoding="utf-8") as log:
    print(f"started {os.getpid()}", file=log)

replies = {
    "-target-select extended-remote 127.0.0.1:2345": "^connected",
    '-break-insert -- "main"': '^done,bkpt={number="1",func="main"}',
    "-stack-list-frames 0 1": '^done,stack=[frame={level="0",func="main"},frame={level="1",func="start"}]',
    "-data-list-register-values x": '^done,register-values=[{number="0",value="0xff"}]',
}
print("(gdb)", flush=True)
for line in sys.stdin:
    line = line.rstrip("\n")
    with transcript.open("a", encoding="utf-8") as log:
        print(line, file=log)
    if line == "-gdb-exit":
        break
    token, cmd = re.fullmatch(r"(\d+)(-.*)", line).groups()
    if cmd.startswith("-target-select"):
        print(r'~"Remote ready\n"')
        print('*stopped,reason="breakpoint-hit"')
    print(token + replies[cmd], flush=True)
"""


def test_gdb_mi_uses_one_process_and_decodes_results(tmp_path):
    program = tmp_path / "mock-gdb"
    program.write_text(f"#!{sys.executable}\n{MOCK_GDB}", encoding="utf-8")
    program.chmod(0o700)
    session = GdbMiSession(gdb_binary=str(program), cwd=tmp_path)
    try:
        connected = session.connect()
        assert connected["status"] == "connected"
        assert connected["token"] == 1
        assert connected["console"] == ["Remote ready\n"]
        assert [(entry["status"], entry["payload"]) for entry in connected["events"]] == [
            ("stopped", {"reason": "breakpoint-hit"}),
        ]
        assert session.is_alive()

        breakpoint = session.set_breakpoint("main")
        assert breakpoint["status"] == "done"
        assert breakpoint["payload"] == {"bkpt": {"number": "1", "func": "main"}}

        backtrace = session.backtrace(max_frames=2)
        assert backtrace["payload"]["stack"] == [
            {"frame": {"level": "0", "func": "main"}},
            {"frame": {"level": "1", "func": "start"}},
        ]
        registers = session.raw_mi("-data-list-register-values x", timeout=2)
        assert registers["token"] == 4
        assert registers["payload"] == {"register-values": [{"number": "0", "value": "0xff"}]}
    finally:
        session.close()

    assert not session.is_alive()
    started, *commands = (tmp_path / "mi.log").read_text(encoding="utf-8").splitlines()
    assert started.startswith("started ")
    assert commands == [
        "1-target-select extended-remote 127.0.0.1:2345",
        '2-break-insert -- "main"',
        "3-stack-list-frames 0 1",
        "4-data-list-register-values x",
        "-gdb-exit",
    ]


STRACE = """\
[pid 100] 03:04:05.001 openat(AT_FDCWD, "/dev/reader", O_RDWR <unfinished ...>
[pid 200] 03:04:05.002 openat(AT_FDCWD, "/dev/display", O_RDWR <unfinished ...>
[pid 100] 03:04:05.003 <... openat resumed>) = 3
[pid 200] 03:04:05.004 <... openat resumed>) = 3
[pid 100] ioctl(3, READER_SETUP, 0 <unfinished ...>
[pid 200] ioctl(3, DISPLAY_WRITE, 0) = -1 EPERM (Operation not permitted)
[pid 100] <... ioctl resumed>) = -1 ENOTTY (Inappropriate ioctl for device)
[pid 100] openat(AT_FDCWD, "/dev/absent", O_RDONLY <unfinished ...>
[pid 200] openat(AT_FDCWD, "/lib/libabsent.so.1", O_RDONLY) = -1 ENOENT (No such file or directory)
[pid 100] <... openat resumed>) = -1 ENOENT (No such file or directory)
[pid 100] openat(AT_FDCWD, "/dev/locked", O_RDWR) = -1 EACCES (Permission denied)
[pid 100] ioctl(3, READER_OK, 0) = 0
[pid 100] close(3) = 0
[pid 100] ioctl(3, READER_STALE, 0) = -1 EBADF (Bad file descriptor)
[pid 200] --- SIGSEGV {si_signo=SIGSEGV, si_code=SEGV_MAPERR, si_addr=NULL} ---
[pid 200] +++ killed by SIGSEGV +++
"""


def test_strace_tracks_unfinished_calls_and_file_descriptors_by_pid(tmp_path):
    trace = tmp_path / "strace.log"
    trace.write_text(STRACE, encoding="utf-8")
    result = analyze_strace(trace)
    assert result["missing_devices"] == ["/dev/absent"]
    assert result["missing_libraries"] == ["/lib/libabsent.so.1"]
    assert result["failed_ioctls"] == [
        {"pid": "200", "fd": 3, "path": "/dev/display", "request": "DISPLAY_WRITE", "errno": "EPERM"},
        {"pid": "100", "fd": 3, "path": "/dev/reader", "request": "READER_SETUP", "errno": "ENOTTY"},
        {"pid": "100", "fd": 3, "path": None, "request": "READER_STALE", "errno": "EBADF"},
    ]
    assert [(entry["syscall"], entry["path"], entry["errno"]) for entry in result["permission_denied"]] == [
        ("ioctl", "/dev/display", "EPERM"),
        ("openat", "/dev/locked", "EACCES"),
    ]
    signal, = result["signals"]
    assert signal["pid"] == "200"
    assert signal["signal"] == "SIGSEGV"
    assert "SEGV_MAPERR" in signal["detail"]
    assert signal["outcome"] == "+++ killed by SIGSEGV +++"
    assert result["summary"] == {
        "missing_devices": 1, "missing_libraries": 1, "failed_ioctls": 3,
        "permission_denied": 2, "signals": 1,
    }


PERF_REPORT = """\
# Samples: 1.25K of event 'cycles'
# Children      Self     Samples    Period  Command   Shared Object    Symbol
     70.00%    10.00%         125       900  sample    sample           [.] worker
     50.00%    50.00%         625      4500  sample    libc.so          [.] memcpy
     20.00%    20.00%         250      1800  sample    sample           [.] worker
     20.00%    20.00%         250      1800  sample    [kernel.kallsyms] [k] schedule
"""


def test_perf_report_sorts_by_aggregated_self_overhead(tmp_path):
    report = tmp_path / "perf-report.txt"
    report.write_text(PERF_REPORT, encoding="utf-8")
    result = analyze_perf(report, top_n=2)
    assert result["total_samples"] == 1250
    assert result["top_hotspots"] == [
        {"overhead": 50.0, "command": "sample", "dso": "libc.so", "symbol": "memcpy"},
        {"overhead": 30.0, "command": "sample", "dso": "sample", "symbol": "worker"},
    ]
    assert result["by_dso"] == {"libc.so": 50.0, "sample": 30.0, "[kernel.kallsyms]": 20.0}


@pytest.mark.parametrize("limit", [0, 1, 14, 80, 4000])
def test_ai_brief_does_not_exceed_character_budget(tmp_path, monkeypatch, limit):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path))
    monkeypatch.setattr("tbusos.debug.shutil.which", lambda command: None)
    result = build_ai_brief(
        cfg, strace_text=STRACE, perf_text=PERF_REPORT,
        console_log="Boot complete\nKernel panic: 诊断错误\n",
        gdb_bt="#0 main at sample.c:10", max_chars=limit,
    )
    assert len(result["brief"]) == result["length"] <= limit
    assert result["truncated"] is (limit < 4000)
    if not result["truncated"]:
        for evidence in ("demo-armv7", "Kernel panic: 诊断错误", "#0 main", "/dev/absent", "memcpy"):
            assert evidence in result["brief"]
