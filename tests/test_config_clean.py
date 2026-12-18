from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shutil

import pytest
import yaml

from tbusos import config
from tbusos.clean import clean_board


REPO_ROOT = Path(__file__).resolve().parents[1]


def make_repo(root, *, with_build_inputs=True):
    for board in ("demo-armv7", "vexpress-a9"):
        shutil.copytree(REPO_ROOT / "boards" / board, root / "boards" / board)
    if with_build_inputs:
        # The shared CLI fixture expects demo-armv7 to pass doctor with tools present.
        demo = root / "boards/demo-armv7"
        (demo / "linux").mkdir()
        (demo / "linux/Makefile").touch()
        (demo / "busybox").touch(mode=0o755)
        settings = yaml.safe_load((demo / "board.yaml").read_text(encoding="utf-8"))
        settings["kernel"]["source_dir"] = "./linux"
        settings["rootfs"]["busybox_binary"] = "./busybox"
        write_board(demo, **settings)
    shutil.copytree(REPO_ROOT / "kconfig", root / "kconfig")
    (root / "pyproject.toml").touch()
    return root


def write_board(directory, **settings):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "board.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return path


def test_discover_boards(tmp_path):
    repo = make_repo(tmp_path)
    local_path = write_board(repo / "boards/local/sample", name="sample")
    (repo / "boards/local/README.md").write_text("local boards\n", encoding="utf-8")
    (repo / "boards/without-config").mkdir()

    boards = config.discover_boards(repo)
    assert set(boards) == {"demo-armv7", "vexpress-a9", "sample"}
    assert boards["sample"].is_local
    assert boards["sample"].config_path == local_path
    assert boards["sample"].board_dir == local_path.parent
    assert not boards["demo-armv7"].is_local
    assert boards["demo-armv7"].config_path == repo / "boards/demo-armv7/board.yaml"

    override = write_board(repo / "boards/local/demo-armv7", name="demo-armv7")
    assert config.discover_boards(repo)["demo-armv7"].config_path == override


def test_board_selection_precedence(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.delenv("TBUSOS_BOARD", raising=False)
    default = repo / ".tbusos-board"
    assert config.load_board_config(repo_root=repo).name == "demo-armv7"

    default.write_text("\n vexpress-a9 \n", encoding="utf-8")
    assert config.load_board_config(repo_root=repo).name == "vexpress-a9"

    monkeypatch.setenv("TBUSOS_BOARD", "demo-armv7")
    assert config.load_board_config(repo_root=repo).name == "demo-armv7"
    assert config.load_board_config("vexpress-a9", repo).name == "vexpress-a9"


def test_relative_paths_use_board_repo_then_common_git_root(tmp_path):
    # Model the linked checkout metadata without running git worktree.
    checkout = tmp_path / "linked"
    board_dir = checkout / "boards/local/sample"
    board_dir.mkdir(parents=True)
    main = tmp_path / "main"
    git_dir = main / ".git/worktrees/linked"
    git_dir.mkdir(parents=True)
    (checkout / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")

    filename = "input.txt"
    for directory in (board_dir, checkout, main):
        (directory / filename).touch()
    for directory in (board_dir, checkout, main):
        assert config.resolve_path(filename, board_dir, checkout) == directory / filename
        (directory / filename).unlink()

    external = tmp_path / "shared-input.tar"
    external.touch()
    assert config.resolve_path("../shared-input.tar", board_dir, checkout) == external


def test_load_and_serialize_external_modules_and_full_boot(tmp_path):
    board_dir = tmp_path / "boards/sample"
    simple_source = board_dir / "modules/simple"
    custom_source = tmp_path / "drivers/custom"
    board_include = board_dir / "compat"
    shared_include = tmp_path / "include/shared"
    for directory in (simple_source, custom_source, board_include, shared_include):
        directory.mkdir(parents=True)

    full_cmdline = "console=ttyAMA0 rdinit=/startup/init"
    bridges = [
        {"id": "aux_console", "socket": "console.sock"},
        {"id": "aux_port", "socket": "port.sock", "port_name": "example.port"},
    ]
    write_board(
        board_dir, name="sample", arch="arm",
        kernel={
            "external_modules": [
                "modules/simple",
                {"name": "custom_module", "source_dir": "drivers/custom",
                 "include_dirs": ["compat", "include/shared"], "extra_cflags": "-DEXAMPLE=1"},
            ],
            "module_install_dir": "usr/lib/extra-modules",
        },
        qemu={"machine": "virt", "full_cmdline": full_cmdline, "serial_bridges": bridges},
    )

    cfg = config.load_board_config("sample", tmp_path)
    assert cfg.kernel.external_modules == [
        {"name": "simple", "source_dir": simple_source, "include_dirs": []},
        {"name": "custom_module", "source_dir": custom_source,
         "include_dirs": [board_include, shared_include], "extra_cflags": "-DEXAMPLE=1"},
    ]
    assert cfg.kernel.module_install_dir == "usr/lib/extra-modules"
    assert cfg.qemu.full_cmdline == full_cmdline
    assert cfg.qemu.serial_bridges == bridges

    serialized = cfg.to_dict()
    assert json.loads(json.dumps(serialized)) == serialized
    assert serialized["kernel"]["external_modules"] == [
        {"name": "simple", "source_dir": str(simple_source), "include_dirs": []},
        {"name": "custom_module", "source_dir": str(custom_source),
         "include_dirs": [str(board_include), str(shared_include)], "extra_cflags": "-DEXAMPLE=1"},
    ]
    assert serialized["kernel"]["module_install_dir"] == "usr/lib/extra-modules"
    assert serialized["qemu"]["full_cmdline"] == full_cmdline
    assert serialized["qemu"]["serial_bridges"] == bridges


def test_validate_board_config_accepts_public_board(tmp_path):
    cfg = config.load_board_config("demo-armv7", make_repo(tmp_path, with_build_inputs=False))
    assert cfg.qemu.display_width is None
    assert cfg.qemu.display_height is None
    assert config.validate_board_config(cfg) == {
        "ok": True, "board": "demo-armv7", "errors": [], "warnings": [],
    }


def test_load_and_validate_display_resolution(tmp_path):
    write_board(
        tmp_path / "boards/sample",
        name="sample",
        arch="arm",
        qemu={"machine": "virt", "display_width": 64, "display_height": 800},
    )
    cfg = config.load_board_config("sample", tmp_path)
    assert (cfg.qemu.display_width, cfg.qemu.display_height) == (64, 800)
    assert config.validate_board_config(cfg)["ok"]


@pytest.mark.parametrize("dimensions", [{"display_width": 480}, {"display_height": 800}])
def test_validate_board_config_requires_both_display_dimensions(tmp_path, dimensions):
    write_board(
        tmp_path / "boards/sample", name="sample", arch="arm",
        qemu={"machine": "virt", **dimensions},
    )
    result = config.validate_board_config(config.load_board_config("sample", tmp_path))
    assert not result["ok"]
    assert result["errors"] == ["qemu.display_width and qemu.display_height must be set together"]


@pytest.mark.parametrize("field,value", [
    ("display_width", True), ("display_width", 63), ("display_width", "480"),
    ("display_height", False), ("display_height", -1), ("display_height", 800.0),
])
def test_validate_board_config_rejects_invalid_display_dimensions(tmp_path, field, value):
    qemu = {"machine": "virt", "display_width": 480, "display_height": 800}
    qemu[field] = value
    write_board(tmp_path / "boards/sample", name="sample", arch="arm", qemu=qemu)
    result = config.validate_board_config(config.load_board_config("sample", tmp_path))
    assert not result["ok"]
    assert result["errors"] == [f"qemu.{field} must be an integer >= 64 (got {value!r})"]


def test_validate_board_config_reports_missing_fields_and_invalid_ports(tmp_path):
    write_board(
        tmp_path / "boards/sample",
        name="sample",
        rootfs={"mode": "cpio_merge"},
        qemu={"ports": {"gdb": 0, "telnet": 65536, "ssh": True}},
    )
    result = config.validate_board_config(config.load_board_config("sample", tmp_path))
    assert not result["ok"]
    assert result["board"] == "sample"
    for field in ("arch", "qemu.machine", "rootfs.ramdisk_cpio", "rootfs.base_cpio",
                  "qemu.ports.gdb", "qemu.ports.telnet", "qemu.ports.ssh"):
        assert any(error.startswith(field + " ") or error.startswith(field + ":")
                   for error in result["errors"]), result


def test_doctor_reports_required_and_optional_tools(tmp_path, monkeypatch):
    cfg = config.load_board_config("demo-armv7", make_repo(tmp_path))
    missing = {"cpio", cfg.qemu.binary}
    monkeypatch.setattr(config.shutil, "which", lambda command: (
        None if command in missing else str(tmp_path / "bin" / command)
    ))

    result = config.doctor(cfg)
    assert result["ok"] is True
    assert result["board"] == cfg.name
    assert all(set(check) == {"name", "status", "detail", "path"} for check in result["checks"])
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["python"]["status"] == checks["pyyaml"]["status"] == "ok"
    assert checks["board.yaml"]["path"] == str(cfg.config_path)
    assert checks["kernel.source"]["path"] == str(cfg.board_dir / "linux")
    assert checks["rootfs.busybox_binary"]["path"] == str(cfg.board_dir / "busybox")
    assert checks["mke2fs"]["status"] == "ok"
    assert checks["cpio"]["status"] == checks[cfg.qemu.binary]["status"] == "warning"
    assert checks[cfg.qemu.binary]["path"] is None
    missing.add("docker")
    result = config.doctor(cfg)
    assert not result["ok"]
    assert any(check["name"] == cfg.qemu.binary and check["status"] == "error"
               for check in result["checks"])


@pytest.fixture
def doctor_board(tmp_path, monkeypatch):
    monkeypatch.setattr(config.shutil, "which", lambda command: str(tmp_path / "bin" / command))
    return config.load_board_config("demo-armv7", make_repo(tmp_path, with_build_inputs=False))


def test_doctor_missing_build_inputs(doctor_board):
    assert config.validate_board_config(doctor_board)["ok"]
    result = config.doctor(doctor_board)
    assert not result["ok"]
    errors = {c["name"]: c["detail"] for c in result["checks"] if c["status"] == "error"}
    assert set(errors) == {"kernel.source", "rootfs.busybox"}
    assert "rootfs.busybox_binary" in errors["rootfs.busybox"]
    assert "/bin/sh" in errors["rootfs.busybox"]


def test_doctor_kernel_source_priority(doctor_board, tmp_path):
    cfg = doctor_board
    cfg.rootfs.busybox_binary = tmp_path / "busybox"
    cfg.rootfs.busybox_binary.touch(mode=0o755)
    source = tmp_path / "source"
    source.mkdir()
    (source / "Makefile").touch()
    archive = tmp_path / "linux.tar"
    archive.touch()
    cached = cfg.paths.linux_src_dir
    cached.mkdir(parents=True)
    (cached / "Makefile").touch()
    cfg.kernel.source_dir = source
    cfg.kernel.source_tarball = archive
    for expected, remove in ((source, source / "Makefile"), (archive, archive), (cached, cached / "Makefile")):
        result = config.doctor(cfg)
        assert result["ok"]
        check, = [c for c in result["checks"] if c["name"] == "kernel.source"]
        assert check["status"] == "ok" and check["path"] == str(expected)
        remove.unlink()
    assert not config.doctor(cfg)["ok"]


@pytest.mark.parametrize("exists", [False, True])
def test_doctor_invalid_configured_busybox(doctor_board, tmp_path, exists):
    cfg = doctor_board
    cfg.rootfs.busybox_binary = tmp_path / "busybox"
    if exists:
        cfg.rootfs.busybox_binary.touch(mode=0o644)
    checks = {c["name"]: c for c in config.doctor(cfg)["checks"]}
    assert checks["rootfs.busybox_binary"]["status"] == "error"


@pytest.mark.parametrize("link", [None, "busybox", "/bin/busybox", "/bin/true", "sh"])
def test_doctor_overlay_shell(doctor_board, tmp_path, link):
    cfg = doctor_board
    cfg.paths.linux_src_dir.mkdir(parents=True)
    (cfg.paths.linux_src_dir / "Makefile").touch()
    lower, upper = tmp_path / "lower", tmp_path / "upper"
    cfg.rootfs.overlay_dirs = [lower, upper]
    for root in cfg.rootfs.overlay_dirs:
        (root / "bin").mkdir(parents=True)
    if link:
        (upper / "bin/sh").symlink_to(link)
    target = lower / ("bin/busybox" if link else "bin/sh")
    assert not config.doctor(cfg)["ok"]
    target.touch(mode=0o644)
    assert not config.doctor(cfg)["ok"]
    target.chmod(0o755)
    result = config.doctor(cfg)
    assert result["ok"] == (link in (None, "busybox", "/bin/busybox"))
    if result["ok"]:
        (upper / "bin" / target.name).touch(mode=0o644)
        assert not config.doctor(cfg)["ok"]


def test_clean_preserves_linux_until_all_files_requested(tmp_path):
    cfg = config.load_board_config("demo-armv7", make_repo(tmp_path))
    paths = cfg.paths
    generated = (paths.out_dir, paths.kernel_build_dir, paths.rootfs_staging_dir,
                 paths.perf_build_dir, paths.data_staging_dir)
    for directory in (*generated, paths.linux_src_dir):
        directory.mkdir(parents=True)
        (directory / "keep-or-remove").touch()

    neighbor = tmp_path / "out/vexpress-a9"
    neighbor.mkdir()
    result = clean_board(cfg)
    assert set(result["removed"]) == {str(path) for path in generated}
    assert all(not path.exists() for path in generated)
    assert result["preserved"] == [str(paths.linux_src_dir)]
    assert (paths.linux_src_dir / "keep-or-remove").is_file()

    paths.out_dir.mkdir()
    result = clean_board(cfg, all_files=True)
    assert set(result["removed"]) == {str(paths.out_dir), str(paths.work_dir)}
    assert result["preserved"] == []
    assert not paths.out_dir.exists()
    assert not paths.work_dir.exists()
    assert neighbor.is_dir()


@pytest.mark.parametrize("escape", ["outside-path", "parent-symlink"])
def test_clean_refuses_out_of_bounds_paths_before_removing_outputs(tmp_path, escape):
    cfg = config.load_board_config("demo-armv7", make_repo(tmp_path / "repo"))
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_text("untouched", encoding="utf-8")
    cfg.paths.out_dir.mkdir(parents=True)

    if escape == "outside-path":
        cfg.paths = replace(cfg.paths, kernel_build_dir=outside)
    else:
        (cfg.repo_root / "work").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="Unsafe cleanup path"):
        clean_board(cfg)
    assert cfg.paths.out_dir.is_dir()
    assert sentinel.read_text(encoding="utf-8") == "untouched"


def assert_mocks_error(cfg, field):
    from tbusos.run import PeripheralStubServer

    existed = cfg.paths.mocks_runtime_dir.exists()
    result = config.validate_board_config(cfg)
    assert not result["ok"]
    with pytest.raises(ValueError) as exc:
        PeripheralStubServer(cfg)
    assert field in str(exc.value)
    assert result["errors"] == [str(exc.value)]
    assert cfg.paths.mocks_runtime_dir.exists() == existed


def test_stub_symlink_escape(tmp_path):
    cfg = config.load_board_config("demo-armv7", make_repo(tmp_path))
    runtime = cfg.paths.mocks_runtime_dir
    runtime.mkdir(parents=True)
    (runtime / "outside").symlink_to(tmp_path)
    cfg.mocks_path.write_text(yaml.safe_dump({"endpoints": [
        {"name": "test", "transport": "unix", "path": "outside/escape.sock"}
    ]}))
    assert_mocks_error(cfg, "endpoints[0].path")
    assert not (tmp_path / "escape.sock").exists()


@pytest.mark.parametrize("content,field", [
    (None, "mocks"), (b"\xff", "mocks"), (b"endpoints: [", "YAML"),
    (b"[]", "mocks"), (b"", "mocks"), (b"{}", "endpoints"),
    (b"endpoints: {}", "endpoints"), (b"endpoints: [null]", "endpoints[0]"),
])
def test_bad_mocks_file(tmp_path, content, field):
    board = tmp_path / "boards/sample"
    write_board(board, name="sample", arch="arm", qemu={"machine": "virt"}, mocks="./broken.yaml")
    if content is not None:
        (board / "broken.yaml").write_bytes(content)
    assert_mocks_error(config.load_board_config("sample", tmp_path), field)


@pytest.mark.parametrize("changes,field", [
    ({"transport": "udp"}, "transport"), ({"name": ""}, "name"),
    ({"path": "../outside"}, "path"), ({"path": "/tmp/absolute"}, "path"),
    ({"transport": "tcp", "port": -1}, "port"), ({"transport": "tcp", "port": True}, "port"),
    ({"transport": "tcp", "port": 65536}, "port"), ({"transport": "tcp"}, "port"),
    ({"rules": {}}, "rules"), ({"rules": [1]}, "rules[0]"),
    ({"framing": []}, "framing"), ({"framing": {"mode": "lines"}}, "framing.mode"),
    ({"rules": [{"match_prefix_hex": "00"}]}, "rules[0].match_prefix_hex"),
    ({"rules": [{"match_bytes": [{"offset": 0, "hex": "00"}]}]}, "rules[0].match_bytes"),
    ({"rules": [{"raw_reply": True}]}, "rules[0].raw_reply"),
    ({"rules": [{"reply_empty_frame": True}]}, "rules[0].reply_empty_frame"),
    ({"rules": [{"reply_template_hex": "00"}]}, "rules[0].reply_template_hex"),
])
def test_invalid_stub_endpoint(tmp_path, changes, field):
    check_bad_endpoint(tmp_path, changes, field)


def check_bad_endpoint(tmp_path, changes, field):
    cfg = config.load_board_config("demo-armv7", make_repo(tmp_path))
    endpoint = {"name": "test", "transport": "unix", **changes}
    cfg.mocks_path.write_text(yaml.safe_dump({"endpoints": [endpoint]}))
    assert_mocks_error(cfg, "endpoints[0]." + field)


@pytest.mark.parametrize("options,field", [
    ({"header_bytes": 3}, "header_bytes"), ({"header_bytes": 2.0}, "header_bytes"),
    ({"endian": "native"}, "endian"), ({"includes_header": 1}, "includes_header"),
    ({"max_frame_bytes": 0}, "max_frame_bytes"), ({"max_frame_bytes": 65536}, "max_frame_bytes"),
    ({"includes_header": True, "max_frame_bytes": 65534}, "max_frame_bytes"),
    ({"header_bytes": 4, "max_frame_bytes": 16777217}, "max_frame_bytes"),
    ({"max_connections": 0}, "max_connections"), ({"idle_timeout_ms": -1}, "idle_timeout_ms"),
])
def test_invalid_framing(tmp_path, options, field):
    check_bad_endpoint(tmp_path, {"framing": {"mode": "length_prefix", **options}},
                       "framing." + field)


@pytest.mark.parametrize("rule,field", [
    ({"match_regex": "["}, "match_regex"), ({"match_hex": "0"}, "match_hex"),
    ({"reply_hex": "zz"}, "reply_hex"), ({"match_prefix_hex": ""}, "match_prefix_hex"),
    ({"match_bytes": []}, "match_bytes"), ({"match_bytes": [{}]}, "match_bytes[0]"),
    ({"match_bytes": [{"offset": -1, "hex": "ab"}]}, "match_bytes[0].offset"),
    ({"match_bytes": [{"offset": 0, "hex": "Z"}]}, "match_bytes[0].hex"),
    ({"partial_bytes": -1}, "partial_bytes"), ({"delay_ms": -2}, "delay_ms"),
    ({"disconnect": 1}, "disconnect"), ({"raw_reply": 1}, "raw_reply"),
    ({"match_bytes": [{"offset": 0, "hex": "01"}], "default": True}, "match_bytes"),
    ({"match_text": "A", "match_regex": "A"}, "match_regex"),
    ({"reply_text": "A", "reply_hex": "41"}, "reply_text"),
    ({"reply_chunk_bytes": 0}, "reply_chunk_bytes"),
    ({"reply_chunk_delay_ms": -1}, "reply_chunk_delay_ms"),
    ({"reply_empty_frame": True, "raw_reply": True}, "reply_empty_frame"),
    ({"reply_hex": "000102", "partial_bytes": 1}, "reply_hex"),
    ({"reply_lrc_hex": "0001"}, "reply_lrc_hex"), ({"reply_text": "abc"}, "reply_text"),
    *[({"match_prefix_hex": "ab", key: value}, "match_prefix_hex")
      for key, value in (("match_hex", "ab"), ("match_text", "t"), ("match_regex", "."), ("default", True))],
    *[({"reply_template_hex": "00", key: value}, "reply_template_hex")
      for key, value in (("reply_hex", "ab"), ("reply_lrc_hex", "ab"), ("reply_text", "t"),
                         ("reply_empty_frame", True))],
    *[({"reply_template_hex": token}, "reply_template_hex")
      for token in ("", "0", "00{lrc}", "{req[-1]}", "{req[1:0]}", "{req[:1]}", "{eval()}")],
])
def test_invalid_framed_rule(tmp_path, rule, field):
    check_bad_endpoint(tmp_path, {
        "framing": {"mode": "length_prefix", "max_frame_bytes": 2}, "rules": [rule],
    }, "rules[0]." + field)
