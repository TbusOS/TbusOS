import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import tarfile

import pytest

from tbusos import build
from tbusos.config import load_board_config

from .test_config_clean import make_repo, write_board


def test_cpio_round_trip_without_creating_device_nodes(tmp_path, monkeypatch):
    source = tmp_path / "source"
    nested = source / "etc"
    nested.mkdir(parents=True)
    nested.chmod(0o750)
    content = b"diagnostic payload\x00\xff"
    (nested / "sample").write_bytes(content)
    (nested / "sample").chmod(0o640)
    (source / "link").symlink_to("etc/sample")

    def unexpected_mknod(*args, **kwargs):
        raise AssertionError("CPIO processing must work without mknod")

    monkeypatch.setattr(build.os, "mknod", unexpected_mknod)
    archive = tmp_path / "root.cpio.gz"
    packed = build.pack_cpio_gz(source, archive)
    assert packed["device_nodes"] >= 2
    assert not (source / "dev").exists()

    output = tmp_path / "unpacked"
    result = build.extract_cpio_gz(archive, output)
    assert result["entries"] == packed["entries"]
    assert (output / "etc/sample").read_bytes() == content
    assert stat.S_IMODE((output / "etc/sample").stat().st_mode) == 0o640
    assert stat.S_IMODE((output / "etc").stat().st_mode) == 0o750
    assert os.readlink(output / "link") == "etc/sample"

    devices = {entry["path"]: entry for entry in result["skipped"]}
    for name, major, minor, mode in (("console", 5, 1, 0o600), ("null", 1, 3, 0o666)):
        path = f"dev/{name}"
        assert devices[path] == {
            "path": path, "mode": stat.S_IFCHR | mode, "major": major, "minor": minor,
        }
        assert not (output / path).exists()


def test_assemble_cpio_merge_rootfs(tmp_path, monkeypatch):
    board_dir = tmp_path / "boards/sample"
    write_board(
        board_dir, name="sample", arch="arm",
        rootfs={
            "mode": "cpio_merge",
            "ramdisk_cpio": "ramdisk.cpio.gz",
            "base_cpio": "base.cpio.gz",
            "overlay_dir": "overlay",
            "data_ext4_mb": 8,
            "data_skeleton_dirs": ["log", "app/state"],
            "inject_tools": {"gdbserver": "gdbserver", "strace": "strace", "perf": "perf"},
        },
    )
    ramdisk = tmp_path / "ramdisk"
    (ramdisk / "etc").mkdir(parents=True)
    (ramdisk / "etc/message").write_text("ramdisk", encoding="utf-8")
    (ramdisk / "lib").mkdir()
    (ramdisk / "lib/obsolete").touch()
    base = tmp_path / "base"
    (base / "lib").mkdir(parents=True)
    (base / "lib/helper.so").write_bytes(b"shared library fixture")
    build.pack_cpio_gz(ramdisk, board_dir / "ramdisk.cpio.gz")
    build.pack_cpio_gz(base, board_dir / "base.cpio.gz")

    (board_dir / "overlay/etc").mkdir(parents=True)
    (board_dir / "overlay/etc/message").write_text("overlay", encoding="utf-8")
    tools = ("gdbserver", "strace", "perf")
    for tool in tools:
        (board_dir / tool).write_text(f"fixture for {tool}\n", encoding="utf-8")

    mkfs = shutil.which("mke2fs") or shutil.which("mkfs.ext4")
    image_tool = mkfs or "mke2fs"
    run = subprocess.run
    mkfs_calls = []

    def run_mkfs(command, **kwargs):
        mkfs_calls.append(command)
        if mkfs:
            return run(command, **kwargs)
        # Validate the image-creation interface on hosts without e2fsprogs.
        Path(command[-2]).write_bytes(b"image fixture")
        return subprocess.CompletedProcess(command, 0)

    cfg = load_board_config("sample", tmp_path)
    def find_tool(command):
        return image_tool if command in {"mke2fs", "mkfs.ext4"} else None

    monkeypatch.setattr(build.shutil, "which", find_tool)
    monkeypatch.setattr(build.subprocess, "run", run_mkfs)

    result = build.assemble_rootfs(cfg)
    staging = tmp_path / "work/sample/rootfs-staging"
    output = tmp_path / "out/sample/rootfs"
    assert (staging / "lib").is_symlink()
    assert os.readlink(staging / "lib") == "base/lib"
    assert (staging / "lib/helper.so").read_bytes() == b"shared library fixture"
    assert not (staging / "lib/obsolete").exists()
    assert (staging / "etc/message").read_text(encoding="utf-8") == "overlay"

    initramfs = output / "initramfs.cpio.gz"
    unpacked = tmp_path / "unpacked"
    build.extract_cpio_gz(initramfs, unpacked)
    assert os.readlink(unpacked / "lib") == "base/lib"
    assert (unpacked / "etc/message").read_text(encoding="utf-8") == "overlay"
    for tool in tools:
        for path in (unpacked / "usr/bin" / tool, cfg.paths.out_debug_tools_dir / tool):
            assert path.read_text(encoding="utf-8") == f"fixture for {tool}\n"
            assert path.stat().st_mode & stat.S_IXUSR

    image = output / "data.ext4"
    assert len(mkfs_calls) == 1
    command = mkfs_calls[0]
    assert command[:5] == [image_tool, "-t", "ext4", "-d", str(cfg.paths.data_staging_dir)]
    assert Path(command[5]).name == image.name
    assert command[6:] == ["8M"]
    assert (cfg.paths.data_staging_dir / "log").is_dir()
    assert (cfg.paths.data_staging_dir / "app/state").is_dir()
    if mkfs:
        assert image.stat().st_size == 8 * 1024 * 1024
        with image.open("rb") as stream:
            stream.seek(1024 + 56)
            assert stream.read(2) == b"\x53\xef"  # ext4 superblock magic

    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert result == {**manifest, "manifest": str(manifest_path)}
    assert manifest["board"] == "sample"
    assert manifest["mode"] == "cpio_merge"
    assert manifest["lib_symlink"] == "base/lib"
    assert manifest["injected_tools"] == {tool: f"/usr/bin/{tool}" for tool in tools}
    assert set(manifest["artifacts"]) == {"initramfs", "data_ext4"}
    for name, path in (("initramfs", initramfs), ("data_ext4", image)):
        assert manifest["artifacts"][name] == {
            "path": str(path), "size_bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }


@pytest.fixture
def busybox_board(tmp_path, monkeypatch):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path, with_build_inputs=False))
    overlay = tmp_path / "overlay"
    (overlay / "bin").mkdir(parents=True)
    cfg.rootfs.overlay_dirs = [overlay]
    monkeypatch.setattr(build.shutil, "which", lambda command: None)
    monkeypatch.setattr(build, "_make_data_image", lambda cfg, image: image.write_bytes(b"image fixture"))
    return cfg


@pytest.mark.parametrize("cmdline", ["", "console=ttyAMA0 rdinit=/sbin/init"])
def test_busybox_init_shells(busybox_board, tmp_path, cmdline):
    cfg = busybox_board
    cfg.qemu.cmdline = cmdline
    binary = tmp_path / "busybox"
    binary.write_bytes(b"busybox fixture")
    binary.chmod(0o755)
    cfg.rootfs.busybox_binary = binary
    build.assemble_rootfs(cfg)
    unpacked = tmp_path / "unpacked"
    build.extract_cpio_gz(cfg.paths.out_rootfs_dir / "initramfs.cpio.gz", unpacked)
    assert os.readlink(unpacked / "bin/sh") == "busybox"
    assert (unpacked / "bin/busybox").stat().st_mode & 0o111
    init = (unpacked / "init").read_text()
    assert init.index("mount -t devtmpfs") < init.index("[ -c /dev/hvc0 ]")
    assert "while " in init and "/bin/sh </dev/hvc0 >/dev/hvc0 2>&1" in init
    assert "done &" in init and "exec /bin/sh </dev/console >/dev/console 2>&1" in init
    subprocess.run(["sh", "-n", str(unpacked / "init")], check=True)


def test_busybox_overlay_supplies_shell_and_custom_init(busybox_board, tmp_path):
    cfg = busybox_board
    cfg.qemu.cmdline = "console=ttyAMA0 rdinit=/custom/start quiet"
    overlay, = cfg.rootfs.overlay_dirs
    (overlay / "bin/sh").symlink_to("/bin/busybox")
    (overlay / "bin/busybox").write_bytes(b"shell fixture")
    (overlay / "bin/busybox").chmod(0o755)
    (overlay / "custom").symlink_to("/bin")
    (overlay / "bin/start").write_bytes(b"#!/bin/sh -e\n")
    (overlay / "bin/start").chmod(0o755)
    (overlay / "init").touch(mode=0o644)  # Only the selected rdinit must be executable.
    build.assemble_rootfs(cfg)
    unpacked = tmp_path / "unpacked"
    build.extract_cpio_gz(cfg.paths.out_rootfs_dir / "initramfs.cpio.gz", unpacked)
    assert os.readlink(unpacked / "bin/sh") == "/bin/busybox"
    assert (unpacked / "bin/start").stat().st_mode & 0o111


@pytest.mark.parametrize("case", [
    "missing", "broken", "cycle", "absolute-host", "escape", "directory", "not-executable",
    "non-executable-busybox", "overlay-breaks-busybox",
])
def test_busybox_rejects_invalid_shell_before_packing(busybox_board, case, monkeypatch):
    cfg = busybox_board
    shell = cfg.rootfs.overlay_dirs[0] / "bin/sh"
    if case == "broken":
        shell.symlink_to("missing")
    elif case == "cycle":
        shell.symlink_to("busybox")
        shell.with_name("busybox").symlink_to("sh")
    elif case == "absolute-host":
        shell.symlink_to("/bin/true")
    elif case == "escape":
        outside = cfg.paths.rootfs_staging_dir.parent / "outside"
        outside.parent.mkdir(parents=True)
        outside.touch(mode=0o755)
        shell.symlink_to("../../outside")
    elif case == "directory":
        shell.mkdir()
    elif case == "not-executable":
        shell.touch(mode=0o644)
    elif case in ("non-executable-busybox", "overlay-breaks-busybox"):
        cfg.rootfs.busybox_binary = cfg.board_dir / "busybox"
        cfg.rootfs.busybox_binary.touch(mode=0o644)
        if case == "overlay-breaks-busybox":
            cfg.rootfs.busybox_binary.chmod(0o755)
            shell.symlink_to("/missing")
    monkeypatch.setattr(build, "pack_cpio_gz", lambda *args: pytest.fail("packed invalid rootfs"))
    with pytest.raises((ValueError, FileNotFoundError), match="/bin/sh"):
        build.assemble_rootfs(cfg)
    assert not (cfg.paths.out_rootfs_dir / "initramfs.cpio.gz").exists()


@pytest.mark.parametrize("cmdline,init,mode,error", [
    ("quiet rdinit=/sbin/missing", None, None, "/sbin/missing"),
    ("rdinit=", None, None, "rdinit"),
    ("quiet", b"#!/bin/sh\n", 0o644, "/init"),
    ("", b"#!/bin/true\n", 0o755, "/bin/true"),
    ("", b"#!  \n", 0o755, "/init"),
])
def test_busybox_rejects_invalid_init(busybox_board, cmdline, init, mode, error):
    cfg = busybox_board
    cfg.qemu.cmdline = cmdline
    overlay, = cfg.rootfs.overlay_dirs
    (overlay / "bin/sh").touch(mode=0o755)
    if init is not None:
        (overlay / "init").write_bytes(init)
        (overlay / "init").chmod(mode)
    with pytest.raises((ValueError, FileNotFoundError), match=error):
        build.assemble_rootfs(cfg)
    assert not (cfg.paths.out_rootfs_dir / "initramfs.cpio.gz").exists()


def test_kernel_source_fallback_uses_archive_then_cache(tmp_path):
    cfg = load_board_config("demo-armv7", make_repo(tmp_path, with_build_inputs=False))
    source = tmp_path / "source"
    source.mkdir()
    cfg.kernel.source_dir = source
    archive = tmp_path / "linux.tar"
    cfg.kernel.source_tarball = archive
    (source / "Makefile").touch()
    with tarfile.open(archive, "w") as stream:
        stream.add(source, arcname="linux")
    assert build.extract_kernel_source(cfg) == source
    (source / "Makefile").unlink()
    assert build.extract_kernel_source(cfg) == cfg.paths.linux_src_dir
    assert (cfg.paths.linux_src_dir / "Makefile").is_file()
    archive.unlink()
    assert build.extract_kernel_source(cfg) == cfg.paths.linux_src_dir


def test_merge_kconfig_fragments_last_override_wins(tmp_path, monkeypatch):
    linux = tmp_path / "linux"
    output = tmp_path / "build"
    output.mkdir()
    config = output / ".config"
    config.write_text("CONFIG_KEEP=y\nCONFIG_PERF=n\n# CONFIG_TRACE is not set\n", encoding="utf-8")
    first = tmp_path / "first.fragment"
    first.write_text("CONFIG_PERF=y\nCONFIG_TRACE=y\nCONFIG_EXTRA=m\n", encoding="utf-8")
    second = tmp_path / "second.fragment"
    second.write_text("# CONFIG_PERF is not set\nCONFIG_TRACE=m\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(build.subprocess, "run", lambda command, **kwargs: calls.append((command, kwargs)))

    env = {"PATH": "/usr/bin"}
    build.merge_kconfig_fragments(linux, output, [first, second], env, "arm", "cross-")

    lines = config.read_text(encoding="utf-8").splitlines()
    assert sorted(lines) == sorted([
        "CONFIG_KEEP=y", "# CONFIG_PERF is not set", "CONFIG_TRACE=m", "CONFIG_EXTRA=m",
    ])
    assert calls == [(
        ["make", "-C", str(linux), "ARCH=arm", "CROSS_COMPILE=cross-", f"O={output}", "olddefconfig"],
        {"cwd": output, "env": env, "check": True},
    )]


def test_build_kernel_and_perf_use_separate_output_trees(tmp_path, monkeypatch):
    cfg = load_board_config("vexpress-a9", make_repo(tmp_path))
    source = tmp_path / "source"
    source.mkdir()
    (source / "Makefile").touch()
    cfg.kernel.source_dir = source
    cfg.kernel.extra_make_args = ["V=1"]
    cfg.kernel.perf_make_flags = ["NO_LIBELF=1"]

    calls = []

    def fake_run(command, **kwargs):
        if command[-1] == "-dumpversion":
            return subprocess.CompletedProcess(command, 0, stdout="12.2\n")
        out_dir = kwargs["cwd"]
        calls.append((command, out_dir))
        if cfg.kernel.defconfig in command:
            (out_dir / ".config").write_text("CONFIG_TEST=y\n", encoding="utf-8")
        elif "zImage" in command:
            boot = out_dir / "arch/arm/boot"
            (boot / "dts").mkdir(parents=True)
            (boot / "zImage").write_bytes(b"kernel fixture")
            (boot / "dts" / cfg.kernel.dtb).write_bytes(b"device tree fixture")
            (out_dir / "vmlinux").write_bytes(b"symbols fixture")
        elif command[2] == str(source / "tools/perf"):
            (out_dir / "perf").write_bytes(b"perf fixture")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setenv("HOSTCC", "gcc")
    monkeypatch.setattr(build.shutil, "which", lambda command: None)
    monkeypatch.setattr(build.subprocess, "run", fake_run)

    kernel = build.build_kernel(cfg, jobs=2)
    perf = build.build_perf(cfg, jobs=3)

    kernel_out = tmp_path / "work/vexpress-a9/kernel-build"
    perf_out = tmp_path / "work/vexpress-a9/perf-build"
    assert [cwd for _, cwd in calls] == [kernel_out, kernel_out, kernel_out, perf_out]
    for command, cwd in calls:
        assert command[:2] == ["make", "-C"]
        assert f"O={cwd}" in command
        assert "ARCH=arm" in command
        assert f"CROSS_COMPILE={cfg.cross_compile}" in command
    assert [command[2] for command, _ in calls] == [str(source)] * 3 + [str(source / "tools/perf")]
    defconfig, olddefconfig, compile_kernel, compile_perf = [command for command, _ in calls]
    assert defconfig[-1] == cfg.kernel.defconfig
    assert olddefconfig[-1] == "olddefconfig"
    assert compile_kernel[-3:] == ["-j2", "zImage", "dtbs"]
    assert {"V=1", "HOSTCFLAGS=-fcommon"} <= set(compile_kernel)
    assert {"-j3", "NO_LIBELF=1", "WERROR=0"} <= set(compile_perf)

    expected = {"zImage": b"kernel fixture", "vmlinux": b"symbols fixture",
                cfg.kernel.dtb: b"device tree fixture"}
    for name, contents in expected.items():
        path = tmp_path / "out/vexpress-a9/kernel" / name
        assert kernel["artifacts"][name] == str(path)
        assert path.read_bytes() == contents
    tool = tmp_path / "out/vexpress-a9/debug/tools/perf"
    assert perf == {"path": str(tool), "libelf": False}
    assert tool.read_bytes() == b"perf fixture"
    assert tool.stat().st_mode & stat.S_IXUSR
    assert set(source.iterdir()) == {source / "Makefile"}


def test_build_external_modules_uses_clean_work_copy(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    board_dir = repo / "boards/sample"
    linux = tmp_path / "linux"
    source = tmp_path / "module-source"
    include_dir = board_dir / "compat headers"
    for directory in (linux, source, include_dir):
        directory.mkdir(parents=True)
    (linux / "Makefile").touch()
    (include_dir / "compat.h").touch()
    source_files = {
        "Makefile": b"obj-m := example.o\n",
        "example.c": b"/* external module fixture */\n",
        "example.o": b"old object",
        "stale.ko": b"old module",
    }
    for name, contents in source_files.items():
        (source / name).write_bytes(contents)
    write_board(
        board_dir, name="sample", arch="arm", cross_compile="example-cross-",
        kernel={
            "source_dir": str(linux),
            "external_modules": [{
                "name": "example", "source_dir": str(source),
                "include_dirs": ["compat headers"], "extra_cflags": "-DEXAMPLE=1",
            }],
        },
    )
    cfg = load_board_config("sample", repo)
    work = repo / "work/sample/modules/example"
    kernel_build = repo / "work/sample/kernel-build"
    output = repo / "out/sample/kernel/modules"
    commands = []

    def fake_run(command, **kwargs):
        if command == ["gcc", "-dumpversion"]:
            return subprocess.CompletedProcess(command, 0, stdout="9.5\n")
        assert command[:3] == ["make", "-C", str(linux)]
        assert kwargs["cwd"] == kernel_build
        assert [arg for arg in command if arg.startswith("O=")] == [f"O={kernel_build}"]
        assert {"ARCH=arm", "CROSS_COMPILE=example-cross-", "-j2"} <= set(command)
        commands.append(command[-1])
        if command[-1] == "modules":
            assert [arg for arg in command if arg.startswith("M=")] == [f"M={work}"]
            flags, = [arg.split("=", 1)[1] for arg in command if arg.startswith("EXTRA_CFLAGS=")]
            assert shlex.split(flags) == [f"-I{include_dir}", "-DEXAMPLE=1"]
            assert {path.name: path.read_bytes() for path in work.iterdir()} == {
                name: source_files[name] for name in ("Makefile", "example.c")
            }
            assert not (work / "Makefile").samefile(source / "Makefile")
            assert not (work / "example.c").samefile(source / "example.c")
            (work / "example.o").write_bytes(b"new object")
            (work / "example.ko").write_bytes(b"new module")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setenv("HOSTCC", "gcc")
    monkeypatch.setattr(build.subprocess, "run", fake_run)

    result = build.build_external_modules(cfg, jobs=2)

    assert commands == ["modules_prepare", "modules"]
    assert {path.name: path.read_bytes() for path in source.iterdir()} == source_files
    assert {path.name: path.read_bytes() for path in output.iterdir()} == {"example.ko": b"new module"}
    assert result == {"artifacts": [str(output / "example.ko")]}


def test_assemble_rootfs_installs_and_records_external_modules(tmp_path, monkeypatch):
    board_dir = tmp_path / "boards/sample"
    install_dir = "lib/extra-modules"
    write_board(
        board_dir, name="sample", arch="arm",
        kernel={"module_install_dir": install_dir},
        rootfs={"mode": "cpio_merge", "ramdisk_cpio": "ramdisk.cpio.gz", "base_cpio": "base.cpio.gz"},
    )
    ramdisk = tmp_path / "ramdisk"
    ramdisk.mkdir()
    base = tmp_path / "base"
    (base / "lib").mkdir(parents=True)
    build.pack_cpio_gz(ramdisk, board_dir / "ramdisk.cpio.gz")
    build.pack_cpio_gz(base, board_dir / "base.cpio.gz")
    cfg = load_board_config("sample", tmp_path)
    modules = cfg.paths.out_kernel_dir / "modules"
    modules.mkdir(parents=True)
    (modules / "example.ko").write_bytes(b"module fixture")

    monkeypatch.setattr(build.shutil, "which", lambda command: None)
    monkeypatch.setattr(build, "_make_data_image", lambda cfg, image: image.write_bytes(b"image fixture"))
    result = build.assemble_rootfs(cfg)

    installed = Path(install_dir) / "example.ko"
    assert (cfg.paths.rootfs_staging_dir / installed).read_bytes() == b"module fixture"
    unpacked = tmp_path / "unpacked"
    build.extract_cpio_gz(cfg.paths.out_rootfs_dir / "initramfs.cpio.gz", unpacked)
    assert (unpacked / installed).read_bytes() == b"module fixture"
    manifest = json.loads((cfg.paths.out_rootfs_dir / "manifest.json").read_text(encoding="utf-8"))
    assert result["installed_modules"] == manifest["installed_modules"] == [f"/{installed.as_posix()}"]
