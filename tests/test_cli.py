import json

import pytest

from tbusos.cli import main

from .test_config_clean import make_repo


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.delenv("TBUSOS_BOARD", raising=False)
    return root


def invoke(capfd, *args, status=0):
    assert main([*args, "--json"]) == status
    output = capfd.readouterr()
    return json.loads(output.out)


def test_cli_config_json_actions(repo, capfd, monkeypatch):
    listed = invoke(capfd, "config", "list")
    assert listed["ok"]
    assert {item["name"] for item in listed["boards"]} == {"demo-armv7", "vexpress-a9"}
    assert listed["default"] == "demo-armv7"

    (repo / ".tbusos-board").write_text("vexpress-a9\n", encoding="utf-8")
    assert invoke(capfd, "config", "show")["name"] == "vexpress-a9"
    monkeypatch.setenv("TBUSOS_BOARD", "demo-armv7")
    assert invoke(capfd, "config", "show")["name"] == "demo-armv7"
    for flag in ("-b", "--board"):
        selected = invoke(capfd, flag, "vexpress-a9", "config", "show")
        assert selected["ok"] and selected["name"] == "vexpress-a9"
        assert selected["qemu"]["machine"] == "vexpress-a9"
        assert selected["paths"]["out_dir"] == str(repo / "out/vexpress-a9")

    valid = invoke(capfd, "config", "validate", "-b", "demo-armv7")
    assert valid == {"ok": True, "board": "demo-armv7", "errors": [], "warnings": []}

    monkeypatch.setattr("tbusos.config.shutil.which", lambda tool: str(repo / "bin" / tool))
    doctor = invoke(capfd, "config", "doctor", "--board", "demo-armv7")
    assert doctor["ok"] and doctor["board"] == "demo-armv7"
    assert any(check["name"] == "board.yaml" and check["status"] == "ok" for check in doctor["checks"])


def test_cli_build_modules_selects_only_external_modules(repo, capfd, monkeypatch):
    def fake_build(cfg, **options):
        assert cfg.name == "demo-armv7"
        assert options == {"modules": True, "kernel": False, "perf": False, "rootfs": False, "jobs": 2}
        return {"board": cfg.name, "modules": {"artifacts": []}}

    monkeypatch.setattr("tbusos.cli.build_board", fake_build)
    result = invoke(capfd, "build", "--modules", "-j", "2")
    assert result == {"ok": True, "board": "demo-armv7", "modules": {"artifacts": []}}


def test_cli_run_start_full_and_mtd_are_mutually_exclusive(repo, capfd, monkeypatch):
    calls = []

    def fake_start(cfg, *, boot_mode, **options):
        calls.append((cfg.name, boot_mode))
        return {"board": cfg.name, "running": True}

    monkeypatch.setattr("tbusos.cli.start_vm", fake_start)
    assert invoke(capfd, "run", "start", "--full")["running"]
    result = invoke(capfd, "run", "start", "--full", "--mtd", status=1)
    assert not result["ok"]
    assert "--mtd: not allowed with argument --full" in result["error"]
    assert calls == [("demo-armv7", "full")]


def test_cli_debug_json_actions(repo, capfd):
    trace = repo / "sample.log"
    trace.write_text('openat(AT_FDCWD, "/dev/demo", O_RDWR) = -1 ENOENT (No such file)\n', encoding="utf-8")

    analysis = invoke(capfd, "debug", "strace", str(trace))
    assert analysis["ok"] and analysis["missing_devices"] == ["/dev/demo"]
    brief = invoke(capfd, "debug", "brief", "--strace", str(trace), "--max-chars", "90")
    assert brief["ok"] and brief["board"] == "demo-armv7"
    assert "missing_devices: 1" in brief["sections"]["Strace"]
    assert brief["length"] == len(brief["brief"]) <= 90
    assert brief["truncated"]


def test_cli_clean_dry_run_json_preserves_all_files(repo, capfd):
    source = repo / "work/demo-armv7/linux"
    build = repo / "work/demo-armv7/kernel-build"
    output = repo / "out/demo-armv7"
    for path in (source, build, output):
        path.mkdir(parents=True)
        (path / "sentinel").touch()

    result = invoke(capfd, "clean", "--dry-run")
    assert result["ok"] and result["dry_run"]
    assert set(result["removed"]) == {str(build), str(output)}
    assert result["preserved"] == [str(source)]
    assert all((path / "sentinel").is_file() for path in (source, build, output))


def test_cli_rejects_profile(repo, capfd):
    result = invoke(capfd, "config", "show", "--profile", "test", status=1)
    assert not result["ok"]
    assert "--profile" in result["error"]
