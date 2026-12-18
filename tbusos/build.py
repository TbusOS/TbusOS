from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

from .config import BoardConfig, guest_executable, kernel_source_input


_DEFAULT_DEVICES = (
    ("dev/console", 5, 1, 0o600),
    ("dev/null", 1, 3, 0o666),
    ("dev/zero", 1, 5, 0o666),
    ("dev/tty", 5, 0, 0o666),
    ("dev/ttyAMA0", 204, 64, 0o660),
    ("dev/hvc0", 229, 0, 0o660),
)
_CHUNK_SIZE = 1024 * 1024


def _relative_path(name: str) -> Path:
    path = Path(name)
    if not name or path.is_absolute() or ".." in path.parts or "\x00" in name:
        raise ValueError(f"Unsafe relative path: {name!r}")
    return path


def _mkdir(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write through directory symlink: {path}")
    path.mkdir(exist_ok=True)


def _archive_path(root: Path, relative: Path) -> Path:
    parent = root
    for part in relative.parts[:-1]:
        parent /= part
        _mkdir(parent)
    return root / relative


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("Truncated newc archive")
    return data


def _copy_cpio_data(stream: BinaryIO, size: int, destination: Optional[BinaryIO] = None) -> None:
    while size:
        chunk = _read_exact(stream, min(size, _CHUNK_SIZE))
        if destination is not None:
            destination.write(chunk)
        size -= len(chunk)


def extract_cpio_gz(archive_path: Path, dest_dir: Path) -> Dict[str, Any]:
    """Extract gzip-compressed newc entries without following archive symlinks."""
    if dest_dir.is_symlink():
        raise ValueError(f"Extraction directory is a symlink: {dest_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    directories = {}
    hardlinks = {}
    modes = {}
    skipped = []
    seen = set()

    with gzip.open(archive_path, "rb") as stream:
        while True:
            header = _read_exact(stream, 110)
            if header[:6] not in (b"070701", b"070702"):
                raise ValueError("Expected a newc CPIO header")
            fields = [int(header[i:i + 8], 16) for i in range(6, 110, 8)]
            ino, mode, _, _, nlink, _, size, dev_major, dev_minor, major, minor, namesize, _ = fields
            raw_name = _read_exact(stream, namesize)
            if not raw_name.endswith(b"\0"):
                raise ValueError("Unterminated newc entry name")
            name = os.fsdecode(raw_name[:-1])
            _read_exact(stream, -(110 + namesize) % 4)
            if name == "TRAILER!!!":
                # Consume the gzip footer so gzip also validates the member CRC.
                while stream.read(_CHUNK_SIZE):
                    pass
                break

            relative = _relative_path(name)
            if relative in seen or (relative == Path(".") and not stat.S_ISDIR(mode)):
                raise ValueError(f"Conflicting newc entry: {name!r}")
            seen.add(relative)
            if stat.S_ISDIR(mode):
                path = _archive_path(dest_dir, relative)
                _mkdir(path)
                directories[path] = mode & 0o7777
                _copy_cpio_data(stream, size)
            elif stat.S_ISREG(mode):
                path = _archive_path(dest_dir, relative)
                key = (dev_major, dev_minor, ino)
                first = hardlinks.get(key) if nlink > 1 else None
                # Unlink existing files so extraction cannot overwrite an inode
                # shared with a file outside the extraction tree.
                path.unlink(missing_ok=True)
                if first is None:
                    with path.open("xb") as destination:
                        _copy_cpio_data(stream, size, destination)
                    if nlink > 1:
                        hardlinks[key] = path
                    modes[path] = mode & 0o7777
                else:
                    if size:
                        with first.open("wb") as destination:
                            _copy_cpio_data(stream, size, destination)
                    os.link(first, path)
            elif stat.S_ISLNK(mode):
                path = _archive_path(dest_dir, relative)
                path.unlink(missing_ok=True)
                path.symlink_to(os.fsdecode(_read_exact(stream, size)))
            else:
                skipped.append({"path": relative.as_posix(), "mode": mode, "major": major, "minor": minor})
                _copy_cpio_data(stream, size)
            _read_exact(stream, -size % 4)

    for path, mode in modes.items():
        path.chmod(mode)
    for path in sorted(directories, key=lambda entry: len(entry.parts), reverse=True):
        path.chmod(directories[path])
    return {"path": str(dest_dir), "entries": len(seen), "skipped": skipped}


def _walk_tree(root: Path):
    for path in sorted(root.iterdir()):
        info = path.lstat()
        yield path, info
        if stat.S_ISDIR(info.st_mode):
            yield from _walk_tree(path)


def _write_cpio_header(
    stream: BinaryIO, name: str, inode: int, mode: int, nlink: int = 1,
    size: int = 0, mtime: int = 0, major: int = 0, minor: int = 0,
) -> None:
    encoded = os.fsencode(name) + b"\0"
    fields = (inode, mode, 0, 0, nlink, mtime, size, 0, 0, major, minor, len(encoded), 0)
    if any(not 0 <= field <= 0xFFFFFFFF for field in fields):
        raise ValueError(f"newc field exceeds 32 bits for {name!r}")
    stream.write(b"070701" + "".join(f"{field:08x}" for field in fields).encode("ascii"))
    stream.write(encoded)
    stream.write(b"\0" * (-(110 + len(encoded)) % 4))


def pack_cpio_gz(
    staging_dir: Path,
    output_path: Path,
    extra_dev_nodes: Optional[List[Tuple[str, int, int, int]]] = None,
) -> Dict[str, Any]:
    """Pack a gzip newc archive with virtual devices specified as (path, major, minor, mode)."""
    staging_dir = staging_dir.resolve(strict=True)
    output_path = output_path.parent.resolve() / output_path.name
    entries = [(path, info) for path, info in _walk_tree(staging_dir) if path != output_path]
    paths = {path.relative_to(staging_dir): info for path, info in entries}
    devices = {}
    virtual_dirs = set()
    for name, major, minor, mode in (*_DEFAULT_DEVICES, *(extra_dev_nodes or [])):
        relative = _relative_path(name.lstrip("/"))
        if relative == Path("."):
            raise ValueError(f"Device name must identify a file: {name!r}")
        if relative in paths:
            continue
        for parent in relative.parents:
            if parent in paths and not stat.S_ISDIR(paths[parent].st_mode):
                raise ValueError(f"Virtual device parent is not a directory: {parent}")
            if parent != Path(".") and parent not in paths:
                virtual_dirs.add(parent)
        devices[relative] = (major, minor, mode)
    if virtual_dirs.intersection(devices):
        raise ValueError("Virtual device conflicts with a virtual directory")

    def identity(info: os.stat_result) -> Tuple[int, int]:
        return info.st_dev, info.st_ino

    remaining = Counter(identity(info) for _, info in entries if stat.S_ISREG(info.st_mode))
    link_counts = remaining.copy()
    inodes = {}
    inode = 0
    device_count = len(devices)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output_path.parent, delete=False) as temp:
        temporary_path = Path(temp.name)
        try:
            with gzip.GzipFile(filename="", mode="wb", fileobj=temp, mtime=0) as stream:
                for path, info in [(staging_dir, staging_dir.stat()), *entries]:
                    name = path.relative_to(staging_dir).as_posix()
                    if name == "TRAILER!!!":
                        raise ValueError("A root entry named TRAILER!!! is reserved by newc")
                    mode = info.st_mode
                    inode += 1
                    entry_inode, nlink, size, major, minor = inode, 1, 0, 0, 0
                    symlink = None
                    if stat.S_ISREG(mode):
                        key = identity(info)
                        entry_inode = inodes.setdefault(key, inode)
                        nlink = link_counts[key]
                        remaining[key] -= 1
                        if not remaining[key]:
                            size = info.st_size
                    elif stat.S_ISLNK(mode):
                        symlink = os.fsencode(os.readlink(path))
                        size = len(symlink)
                    elif stat.S_ISDIR(mode):
                        nlink = info.st_nlink
                    elif stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
                        major, minor = os.major(info.st_rdev), os.minor(info.st_rdev)
                        device_count += 1
                    elif not stat.S_ISFIFO(mode):
                        raise ValueError(f"Unsupported newc entry: {path}")

                    _write_cpio_header(
                        stream, name, entry_inode, mode, nlink, size,
                        max(0, int(info.st_mtime)), major, minor,
                    )
                    if symlink is not None:
                        stream.write(symlink)
                    elif size:
                        with path.open("rb") as source:
                            _copy_cpio_data(source, size, stream)
                    stream.write(b"\0" * (-size % 4))

                for directory in sorted(virtual_dirs):
                    inode += 1
                    _write_cpio_header(stream, directory.as_posix(), inode, stat.S_IFDIR | 0o755, nlink=2)
                for path, (major, minor, mode) in sorted(devices.items()):
                    inode += 1
                    _write_cpio_header(
                        stream, path.as_posix(), inode, stat.S_IFCHR | (mode & 0o7777),
                        major=major, minor=minor,
                    )
                _write_cpio_header(stream, "TRAILER!!!", 0, 0)
            temp.close()
            temporary_path.replace(output_path)
        finally:
            temporary_path.unlink(missing_ok=True)
    return {"path": str(output_path), "entries": inode, "device_nodes": device_count}


def _check_workspace(cfg: BoardConfig, path: Path) -> None:
    root = cfg.repo_root.resolve()
    if not cfg.name or cfg.name in (".", "..") or Path(cfg.name).name != cfg.name:
        raise ValueError(f"Invalid board name: {cfg.name!r}")
    if not any(base == path or base in path.parents for base in (
        root / "work" / cfg.name, root / "out" / cfg.name,
    )) or path.resolve() != path:
        raise ValueError(f"Unsafe board workspace path: {path}")


def _workspace_dir(cfg: BoardConfig, path: Path) -> Path:
    _check_workspace(cfg, path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _reset_dir(cfg: BoardConfig, path: Path) -> Path:
    _check_workspace(cfg, path)
    if path.exists():
        # Restore owner access on directories left with read-only archive modes.
        for directory, _, _ in os.walk(path):
            directory = Path(directory)
            directory.chmod(stat.S_IMODE(directory.stat().st_mode) | 0o700)
        shutil.rmtree(path)
    return _workspace_dir(cfg, path)


def _build_env(cfg: BoardConfig) -> Dict[str, str]:
    return {**os.environ, "TMPDIR": str(_workspace_dir(cfg, cfg.paths.work_dir / "tmp"))}


def extract_kernel_source(cfg: BoardConfig) -> Path:
    """Find a configured source tree or cache a tarball extraction by identity."""
    source = kernel_source_input(cfg)
    if source is None:
        raise FileNotFoundError(f"No kernel source tree with Makefile or source tarball found for {cfg.name}")
    if source.is_dir():
        return source.resolve()
    linux = cfg.paths.linux_src_dir
    tarball = source.resolve(strict=True)
    if linux in tarball.parents:
        raise ValueError(f"Kernel tarball must be outside the extraction directory: {tarball}")
    _check_workspace(cfg, linux)
    stamp = linux / ".tbusos-extracted"
    info = tarball.stat()
    identity = {"path": str(tarball), "size_bytes": info.st_size, "mtime_ns": info.st_mtime_ns}
    if stamp.is_file() and not stamp.is_symlink() and (linux / "Makefile").is_file():
        try:
            if json.loads(stamp.read_text(encoding="utf-8")) == identity:
                return linux
        except (UnicodeError, ValueError):
            pass
    _reset_dir(cfg, linux)
    subprocess.run(
        ["tar", "-xf", str(tarball), "--strip-components=1", "--no-same-owner", "-C", str(linux)],
        cwd=linux, env=_build_env(cfg), check=True,
    )
    if not (linux / "Makefile").is_file():
        raise ValueError(f"Kernel archive did not produce a Makefile: {tarball}")
    stamp.unlink(missing_ok=True)
    stamp.write_text(json.dumps(identity) + "\n", encoding="utf-8")
    return linux


def _kernel_make(
    linux: Path, build_dir: Path, arch: str, cross_compile: str,
    extra_args: Optional[List[str]] = None,
) -> List[str]:
    return [
        "make", "-C", str(linux), *(extra_args or []),
        f"ARCH={arch}", f"CROSS_COMPILE={cross_compile}", f"O={build_dir}",
    ]


_KCONFIG_LINE = re.compile(r"^(CONFIG_[A-Za-z0-9_]+)=|^# (CONFIG_[A-Za-z0-9_]+) is not set$")


def merge_kconfig_fragments(
    linux_src: Path, build_dir: Path, fragments: List[Path], env: Dict[str, str],
    arch: str, cross_compile: str,
) -> None:
    config = build_dir / ".config"
    if fragments:
        original = config.read_text(encoding="utf-8")
        script = linux_src / "scripts/kconfig/merge_config.sh"
        merged = False
        if os.access(script, os.X_OK):
            try:
                result = subprocess.run(
                    [str(script), "-m", "-O", str(build_dir), str(config), *map(str, fragments)],
                    cwd=build_dir, env=env,
                )
                merged = result.returncode == 0
            except OSError:
                pass
        if not merged:
            overrides = {}
            for fragment in fragments:
                for line in fragment.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    match = _KCONFIG_LINE.match(line)
                    if match:
                        overrides[match[1] or match[2]] = line
            lines = []
            for line in original.splitlines():
                match = _KCONFIG_LINE.match(line.strip())
                if not match or (match[1] or match[2]) not in overrides:
                    lines.append(line)
            config.unlink(missing_ok=True)
            config.write_text("\n".join([*lines, *overrides.values()]) + "\n", encoding="utf-8")
    subprocess.run(
        [*_kernel_make(linux_src, build_dir, arch, cross_compile), "olddefconfig"],
        cwd=build_dir, env=env, check=True,
    )


def _jobs(jobs: Optional[int]) -> str:
    count = (os.cpu_count() or 1) if jobs is None else jobs
    if count < 1:
        raise ValueError("jobs must be positive")
    return f"-j{count}"


def _build_directory(cfg: BoardConfig, path: Path, linux: Path) -> Path:
    if path == linux or linux in path.parents or path in linux.parents:
        raise ValueError(f"Build directory overlaps the kernel source: {path}")
    return _workspace_dir(cfg, path)


def _copy_artifact(source: Path, target: Path, executable: bool = False) -> None:
    if source == target:
        if not source.is_file():
            raise FileNotFoundError(source)
        if not executable or source.stat().st_mode & 0o111 == 0o111:
            return
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        temporary_path = Path(temp.name)
        try:
            temp.close()
            shutil.copy2(source, temporary_path)
            if executable:
                temporary_path.chmod(stat.S_IMODE(temporary_path.stat().st_mode) | 0o111)
            temporary_path.replace(target)
        finally:
            temporary_path.unlink(missing_ok=True)


def _host_gcc_needs_fcommon(env: Dict[str, str]) -> bool:
    compiler = shlex.split(env.get("HOSTCC", "gcc"))
    if not compiler:
        return False
    try:
        result = subprocess.run(
            [*compiler, "-dumpversion"], env=env, capture_output=True, text=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    major = result.stdout.strip().split(".")[0]
    return major.isdigit() and int(major) >= 10


def _uses_modversions(build_dir: Path) -> bool:
    config = build_dir / ".config"
    return config.is_file() and "CONFIG_MODVERSIONS=y" in config.read_text(encoding="utf-8").splitlines()


def build_external_modules(cfg: BoardConfig, jobs: Optional[int] = None) -> Dict[str, Any]:
    if not cfg.kernel.external_modules:
        return {"artifacts": []}

    linux = extract_kernel_source(cfg)
    build_dir = _build_directory(cfg, cfg.paths.kernel_build_dir, linux)
    output = cfg.paths.out_kernel_dir / "modules"
    source_paths = [linux, build_dir]
    modules = {}
    for module in cfg.kernel.external_modules:
        name = module["name"]
        if name in ("", ".", "..") or Path(name).name != name:
            raise ValueError(f"Invalid external module name: {name!r}")
        if name in modules:
            raise ValueError(f"Duplicate external module name: {name!r}")
        source = Path(module["source_dir"]).resolve(strict=True)
        if not source.is_dir():
            raise ValueError(f"External module source is not a directory: {source}")
        includes = [Path(path).resolve() for path in module.get("include_dirs", [])]
        work = cfg.paths.work_dir / "modules" / name
        modules[name] = (source, includes, work, module.get("extra_cflags", ""))
        source_paths.extend((source, *includes))

    work_dirs = [work for _, _, work, _ in modules.values()]
    for directory in [output, *work_dirs]:
        _check_workspace(cfg, directory)
        if any(
            directory == path or directory in path.parents or path in directory.parents
            for path in source_paths
        ):
            raise ValueError(f"External module directory overlaps a build input: {directory}")

    env = _build_env(cfg)
    make = _kernel_make(linux, build_dir, cfg.arch, cfg.cross_compile, cfg.kernel.extra_make_args)
    if _host_gcc_needs_fcommon(env):
        make.append("HOSTCFLAGS=-fcommon")
    make.append(_jobs(jobs))
    subprocess.run([*make, "modules_prepare"], cwd=build_dir, env=env, check=True)
    if _uses_modversions(build_dir) and not (build_dir / "Module.symvers").is_file():
        # Older Kbuild releases omit symbol CRCs from modules_prepare and zImage.
        subprocess.run([*make, "vmlinux", "modules"], cwd=build_dir, env=env, check=True)

    ignore = shutil.ignore_patterns(
        "*.o", "*.ko", "*.cmd", "*.mod", "*.mod.c", ".tmp_versions",
        "Module.symvers", "modules.order", ".git", ".svn",
    )
    artifacts = {}
    for name, (source, includes, work, extra_cflags) in modules.items():
        _reset_dir(cfg, work)
        shutil.copytree(source, work, ignore=ignore, dirs_exist_ok=True)
        for directory, _, _ in os.walk(work):
            path = Path(directory)
            path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o700)

        cflags = " ".join([*(shlex.quote(f"-I{path}") for path in includes), extra_cflags]).strip()
        command = [*make, f"M={work}"]
        if cflags:
            command.append(f"EXTRA_CFLAGS={cflags}")
        subprocess.run([*command, "modules"], cwd=build_dir, env=env, check=True)
        compiled = sorted(path for path in work.rglob("*.ko") if path.is_file())
        if not compiled:
            raise FileNotFoundError(f"External module {name!r} produced no .ko files in {work}")
        for artifact in compiled:
            if artifact.name in artifacts:
                raise ValueError(f"Duplicate external module artifact: {artifact.name}")
            artifacts[artifact.name] = artifact

    with tempfile.TemporaryDirectory(dir=_workspace_dir(cfg, output.parent)) as directory:
        completed = Path(directory) / "modules"
        completed.mkdir()
        for name, source in artifacts.items():
            _copy_artifact(source, completed / name)
        _reset_dir(cfg, output)
        completed.replace(output)
    return {"artifacts": [str(output / name) for name in artifacts]}


def build_kernel(cfg: BoardConfig, jobs: Optional[int] = None) -> Dict[str, Any]:
    linux = extract_kernel_source(cfg)
    build_dir = _build_directory(cfg, cfg.paths.kernel_build_dir, linux)
    output = _build_directory(cfg, cfg.paths.out_kernel_dir, linux)
    env = _build_env(cfg)
    make = _kernel_make(linux, build_dir, cfg.arch, cfg.cross_compile, cfg.kernel.extra_make_args)
    subprocess.run([*make, cfg.kernel.defconfig or "defconfig"], cwd=build_dir, env=env, check=True)
    merge_kconfig_fragments(linux, build_dir, cfg.kernel.fragments, env, cfg.arch, cfg.cross_compile)
    if _host_gcc_needs_fcommon(env):
        make.append("HOSTCFLAGS=-fcommon")
    boot_dir = build_dir / "arch" / cfg.arch / "boot"
    artifacts = {"zImage": boot_dir / "zImage", "vmlinux": build_dir / "vmlinux"}
    targets = ["zImage"]
    dtb = cfg.kernel.dtb
    if dtb:
        targets.append("dtbs")
    if cfg.kernel.external_modules and _uses_modversions(build_dir):
        targets.append("modules")
    subprocess.run([*make, _jobs(jobs), *targets], cwd=build_dir, env=env, check=True)
    if dtb:
        relative = _relative_path(dtb)
        dtb_dir = boot_dir / "dts"
        source = dtb_dir / relative
        if not source.is_file() and len(relative.parts) == 1:
            matches = sorted(dtb_dir.rglob(relative.name))
            if len(matches) == 1:
                source = matches[0]
        artifacts[relative.name] = source
    result = {"artifacts": {name: str(output / name) for name in artifacts}}
    if cfg.kernel.external_modules:
        result["modules"] = build_external_modules(cfg, jobs)
    for name, source in artifacts.items():
        _copy_artifact(source, output / name)
    return result


def _compiler_sysroot(cfg: BoardConfig) -> Optional[Path]:
    compiler = shutil.which(f"{cfg.cross_compile}gcc")
    if compiler:
        try:
            result = subprocess.run(
                [compiler, "-print-sysroot"], capture_output=True, text=True, check=True,
            )
        except subprocess.CalledProcessError:
            return None
        root = result.stdout.strip()
        if root:
            return Path(root).resolve()
    return None


_PERF_DISABLED_FEATURES = (
    "LIBUNWIND", "DWARF", "SLANG", "GTK2", "LIBPERL", "LIBPYTHON", "DEMANGLE", "LIBNUMA",
    "LIBAUDIT", "LIBCRYPTO", "LZMA", "ZLIB", "LIBBIONIC", "AUXTRACE", "JVMTI", "LIBBABELTRACE",
    "SDT", "BACKTRACE",
)


def build_perf(cfg: BoardConfig, jobs: Optional[int] = None) -> Dict[str, Any]:
    linux = extract_kernel_source(cfg)
    build_dir = _build_directory(cfg, cfg.paths.perf_build_dir, linux)
    output = _build_directory(cfg, cfg.paths.out_debug_tools_dir, linux) / "perf"
    env = _build_env(cfg)
    make = [
        "make", "-C", str(linux / "tools/perf"), _jobs(jobs), "WERROR=0",
        *(f"NO_{feature}=1" for feature in _PERF_DISABLED_FEATURES),
        *cfg.kernel.perf_make_flags,
        f"O={build_dir}", f"ARCH={cfg.arch}", f"CROSS_COMPILE={cfg.cross_compile}",
    ]
    sysroot = _compiler_sysroot(cfg)
    libelf = (
        sysroot is not None and (sysroot / "usr/include/libelf.h").is_file()
        and (sysroot / "usr/lib/libelf.a").is_file()
        and "NO_LIBELF=1" not in cfg.kernel.perf_make_flags
    )
    if libelf:
        result = subprocess.run(
            [*make, f"EXTRA_CFLAGS=-I{sysroot / 'usr/include'} -Wno-error",
             f"LDFLAGS=-L{sysroot / 'usr/lib'}"],
            cwd=build_dir, env=env,
        )
        libelf = result.returncode == 0
        if not libelf:
            _reset_dir(cfg, build_dir)
    if not libelf:
        subprocess.run([*make, "NO_LIBELF=1"], cwd=build_dir, env=env, check=True)
    _copy_artifact(build_dir / "perf", output, executable=True)
    return {"path": str(output), "libelf": libelf}


_BUSYBOX_INIT = """#!/bin/sh
export PATH=/bin:/sbin:/usr/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
if [ -c /dev/hvc0 ]; then
    while :; do
        /bin/sh </dev/hvc0 >/dev/hvc0 2>&1
        sleep 1
    done &
fi
echo TBUSOS_READY
exec /bin/sh </dev/console >/dev/console 2>&1
"""


def _validate_busybox_rootfs(staging: Path, cmdline: str) -> None:
    guest_executable([staging], "/bin/sh")
    init = "/init"
    for arg in shlex.split(cmdline):
        if arg == "--":
            break
        if arg.startswith("rdinit="):
            init = arg.split("=", 1)[1]
    if not init:
        raise ValueError("rdinit= requires a guest executable path")
    path = guest_executable([staging], init)
    with path.open("rb") as stream:
        header = stream.readline(256)
    if header.startswith(b"#!"):
        interpreter = re.split(rb"[ \t]", header[2:].rstrip(b"\n").lstrip(b" \t"), 1)[0]
        if not interpreter:
            raise ValueError(f"{init}: missing script interpreter")
        guest_executable([staging], os.fsdecode(interpreter))


def _guest_directory(staging: Path, path: Path) -> Path:
    """Resolve a staging directory without allowing a link to redirect writes outside it."""
    real = path.resolve()
    if real != staging and staging not in real.parents:
        raise ValueError(f"Rootfs directory leads outside staging: {path}")
    real.mkdir(parents=True, exist_ok=True)
    return real


def _apply_overlay(source: Path, staging: Path, target: Path) -> None:
    if not source.is_dir():
        raise FileNotFoundError(f"Rootfs overlay directory not found: {source}")
    for entry in sorted(source.iterdir()):
        destination = target / entry.name
        if entry.is_symlink():
            destination.unlink(missing_ok=True)
            destination.symlink_to(os.readlink(entry))
        elif entry.is_dir():
            directory = _guest_directory(staging, destination)
            _apply_overlay(entry, staging, directory)
            # A directory symlink may refer to another overlay destination.
            if not destination.is_symlink():
                shutil.copymode(entry, directory)
        elif entry.is_file():
            _copy_artifact(entry, destination)
            if entry.suffix == ".sh":
                destination.chmod(stat.S_IMODE(destination.stat().st_mode) | 0o755)
        else:
            raise ValueError(f"Unsupported overlay entry: {entry}")


def _remove_entry(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def _merge_rootfs(cfg: BoardConfig, staging: Path) -> str:
    rootfs = cfg.rootfs
    if rootfs.ramdisk_cpio is None or rootfs.base_cpio is None:
        raise ValueError("cpio_merge requires both ramdisk_cpio and base_cpio")
    base = _relative_path(rootfs.base_mount_dir)
    if base == Path(".") or base.parts[0] == "lib":
        raise ValueError("base_mount_dir must be a separate directory from lib")
    extract_cpio_gz(rootfs.ramdisk_cpio, staging)
    extract_cpio_gz(rootfs.base_cpio, _archive_path(staging, base))

    target = _relative_path(rootfs.lib_symlink_target)
    if target == Path("base/lib"):
        target = base / "lib"
    lib = staging / "lib"
    _remove_entry(lib)
    lib.symlink_to(target)
    startup_bin = staging / "startup/bin"
    bin_dir = staging / "bin"
    if startup_bin.is_dir() and not (bin_dir.exists() or bin_dir.is_symlink()):
        bin_dir.symlink_to("startup/bin")
        sbin = staging / "sbin"
        if not (sbin.exists() or sbin.is_symlink()):
            sbin.symlink_to("startup/sbin")
    return target.as_posix()


def _busybox_rootfs(cfg: BoardConfig, staging: Path) -> None:
    for directory in ("bin", "sbin", "etc/init.d", "proc", "sys", "dev", "tmp", "mnt/host", "data", "usr/bin"):
        (staging / directory).mkdir(parents=True, exist_ok=True)
    (staging / "tmp").chmod(0o1777)
    init = staging / "init"
    init.write_text(_BUSYBOX_INIT, encoding="utf-8")
    init.chmod(0o755)
    (staging / "sbin/init").symlink_to("../init")
    if cfg.rootfs.busybox_binary is not None:
        # Preserve input permissions so the final check sees a non-executable
        # BusyBox unless an overlay supplies a usable replacement.
        _copy_artifact(cfg.rootfs.busybox_binary, staging / "bin/busybox")
        for applet in ("sh", "mount", "umount", "ls", "cat", "mkdir", "dmesg", "ps", "sleep", "uname"):
            (staging / "bin" / applet).symlink_to("busybox")


def _inject_tools(cfg: BoardConfig, staging: Path) -> Dict[str, str]:
    output = _workspace_dir(cfg, cfg.paths.out_debug_tools_dir)
    sysroot = _compiler_sysroot(cfg)
    cross_gcc = shutil.which(f"{cfg.cross_compile}gcc")
    roots = []
    if sysroot is not None:
        roots.extend((sysroot, sysroot.parent))
    if cross_gcc:
        compiler = Path(cross_gcc).absolute()
        roots.extend((compiler.parent.parent, compiler.resolve().parent.parent))
    injected = {}
    for name in ("gdbserver", "strace", "perf"):
        configured = cfg.rootfs.inject_tools.get(name)
        if configured is False:
            continue
        if isinstance(configured, (Path, str)) and configured != "auto":
            source = Path(configured).resolve(strict=True)
        elif name == "perf":
            source = output / name
            if not source.is_file():
                continue
        else:
            source = next(
                (path for root in roots if (path := root / "debug-root/usr/bin" / name).is_file()),
                None,
            )
            if source is None:
                continue
        tool_dir = _guest_directory(staging, staging / "usr/bin")
        _copy_artifact(source, tool_dir / name, executable=True)
        if source == output / name and source.is_symlink():
            source = source.resolve(strict=True)
        _copy_artifact(source, output / name, executable=True)
        injected[name] = f"/usr/bin/{name}"
    return injected


def _install_modules(cfg: BoardConfig, staging: Path) -> List[str]:
    output = cfg.paths.out_kernel_dir / "modules"
    _check_workspace(cfg, output)
    artifacts = sorted(path for path in output.glob("*.ko") if path.is_file())
    if not artifacts:
        return []
    relative = _relative_path(cfg.kernel.module_install_dir)
    destination = _guest_directory(staging, staging / relative)
    for path in artifacts:
        _copy_artifact(path, destination / path.name)
    return [f"/{(relative / path.name).as_posix()}" for path in artifacts]


def _make_data_image(cfg: BoardConfig, image: Path) -> None:
    mkfs = shutil.which("mke2fs") or shutil.which("mkfs.ext4")
    if mkfs is None:
        raise FileNotFoundError("mke2fs or mkfs.ext4 is required to build data.ext4")
    size = cfg.rootfs.data_ext4_mb
    if type(size) is not int or size < 1:
        raise ValueError("data_ext4_mb must be a positive integer")
    staging = _reset_dir(cfg, cfg.paths.data_staging_dir)
    for name in cfg.rootfs.data_skeleton_dirs:
        (staging / _relative_path(name)).mkdir(parents=True, exist_ok=True)
    image.unlink(missing_ok=True)
    subprocess.run(
        [mkfs, "-t", "ext4", "-d", str(staging), str(image), f"{size}M"],
        cwd=staging, env=_build_env(cfg), check=True,
    )


def _artifact_info(path: Path) -> Dict[str, Any]:
    sha256 = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(_CHUNK_SIZE), b""):
            sha256.update(chunk)
    return {"path": str(path), "size_bytes": path.stat().st_size, "sha256": sha256.hexdigest()}


def assemble_rootfs(cfg: BoardConfig) -> Dict[str, Any]:
    mode = cfg.rootfs.mode
    output = _workspace_dir(cfg, cfg.paths.out_rootfs_dir)
    images = {"initramfs": output / "initramfs.cpio.gz", "data_ext4": output / "data.ext4"}
    manifest_path = output / "manifest.json"
    injected = {}
    installed_modules = []
    lib_link = None
    with tempfile.TemporaryDirectory(dir=output) as directory:
        temporary = {name: Path(directory) / path.name for name, path in images.items()}
        if mode == "prebuilt":
            if cfg.rootfs.prebuilt_initramfs is None:
                raise ValueError("prebuilt rootfs requires prebuilt_initramfs")
            _copy_artifact(cfg.rootfs.prebuilt_initramfs, temporary["initramfs"])
        elif mode in ("cpio_merge", "busybox"):
            rootfs = cfg.rootfs
            staging_path = cfg.paths.rootfs_staging_dir
            overlays = rootfs.overlays
            inputs = [rootfs.ramdisk_cpio, rootfs.base_cpio, rootfs.busybox_binary, *overlays]
            inputs.extend(value for value in rootfs.inject_tools.values() if isinstance(value, Path))
            for path in inputs:
                if path is None:
                    continue
                resolved = path.resolve()
                for staging_dir in (staging_path, cfg.paths.data_staging_dir):
                    if resolved == staging_dir or staging_dir in resolved.parents or resolved in staging_dir.parents:
                        raise ValueError(f"Rootfs input overlaps a staging directory: {path}")
            staging = _reset_dir(cfg, staging_path)
            if mode == "cpio_merge":
                lib_link = _merge_rootfs(cfg, staging)
            else:
                _busybox_rootfs(cfg, staging)
            for overlay in overlays:
                _apply_overlay(overlay, staging, staging)
            if lib_link is not None and (
                not (staging / "lib").is_symlink() or os.readlink(staging / "lib") != lib_link
            ):
                raise ValueError("Rootfs overlay replaced the configured lib symlink")
            injected = _inject_tools(cfg, staging)
            installed_modules = _install_modules(cfg, staging)
            if mode == "busybox":
                _validate_busybox_rootfs(staging, cfg.qemu.cmdline)
            pack_cpio_gz(staging, temporary["initramfs"])
        else:
            raise ValueError(f"Unsupported rootfs mode: {mode!r}")

        if mode == "prebuilt" and cfg.rootfs.prebuilt_data_ext4 is not None:
            _copy_artifact(cfg.rootfs.prebuilt_data_ext4, temporary["data_ext4"])
        else:
            _make_data_image(cfg, temporary["data_ext4"])

        artifacts = {}
        for name, path in images.items():
            artifacts[name] = _artifact_info(temporary[name])
            artifacts[name]["path"] = str(path)
        manifest = {
            "board": cfg.name,
            "built_at": datetime.now(timezone.utc).isoformat(),
            "mode": mode,
            "artifacts": artifacts,
            "injected_tools": injected,
            "installed_modules": installed_modules,
            "lib_symlink": lib_link,
        }
        temp_manifest = Path(directory) / manifest_path.name
        temp_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        manifest_path.unlink(missing_ok=True)
        for name, path in images.items():
            temporary[name].replace(path)
        temp_manifest.replace(manifest_path)
    return {**manifest, "manifest": str(manifest_path)}


def build_board(
    cfg: BoardConfig, kernel: bool = False, perf: bool = False, rootfs: bool = False,
    jobs: Optional[int] = None, modules: bool = False,
) -> Dict[str, Any]:
    if not (kernel or perf or rootfs or modules):
        kernel = bool(
            cfg.kernel.defconfig or cfg.kernel.source_dir or cfg.kernel.source_tarball
            or (cfg.paths.linux_src_dir / "Makefile").is_file()
        )
        perf = cfg.kernel.build_perf
        rootfs = True
    result = {"board": cfg.name}
    if kernel:
        result["kernel"] = build_kernel(cfg, jobs)
    elif modules:
        result["modules"] = build_external_modules(cfg, jobs)
    if perf:
        result["perf"] = build_perf(cfg, jobs)
    if rootfs:
        result["rootfs"] = assemble_rootfs(cfg)
    return result
