from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import stub_schema

try:
    import yaml
except ImportError:
    yaml = None


def find_repo_root(start: Optional[Path] = None) -> Path:
    current = (start if start is not None else Path.cwd()).resolve()
    for directory in (current, *current.parents):
        if (directory / "boards").is_dir() and (
            (directory / "pyproject.toml").is_file() or (directory / ".git").exists()
        ):
            return directory
    raise FileNotFoundError(f"TbusOS repository not found above {current}")


def find_git_main_root(repo_root: Path) -> Optional[Path]:
    """Locate the checkout owning a linked worktree's common Git directory."""
    repo_root = repo_root.resolve()
    marker = repo_root / ".git"
    if not marker.is_file():
        return None
    try:
        prefix, _, value = marker.read_text(encoding="utf-8").strip().partition(":")
        if prefix != "gitdir" or not value.strip():
            return None
        git_dir = (repo_root / value.strip()).resolve()
        common_value = (git_dir / "commondir").read_text(encoding="utf-8").strip()
        common_dir = (git_dir / common_value).resolve()
    except (OSError, UnicodeError):
        try:
            result = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return None
        common_dir = (repo_root / result.stdout.strip()).resolve()

    if common_dir.name == ".git" and common_dir.is_dir() and common_dir.parent != repo_root:
        return common_dir.parent
    return None


def resolve_path(raw: Optional[str], board_dir: Path, repo_root: Path) -> Optional[Path]:
    if not raw:
        return None
    path = Path(raw)
    if path.is_absolute():
        return path
    for directory in (board_dir, repo_root):
        candidate = directory / path
        if candidate.exists():
            return candidate.resolve()
    main_root = find_git_main_root(repo_root)
    if main_root is not None:
        candidate = main_root / path
        if candidate.exists():
            return candidate.resolve()
    fallback = board_dir if raw.startswith("./") else repo_root
    return (fallback / path).resolve()


@dataclass(frozen=True)
class BoardRef:
    name: str
    board_dir: Path
    config_path: Path
    is_local: bool


def discover_boards(repo_root: Optional[Path] = None) -> Dict[str, BoardRef]:
    """Find board configurations, with local definitions overriding public ones."""
    root = repo_root.resolve() if repo_root is not None else find_repo_root()
    boards = root / "boards"
    discovered = {}
    for directory, is_local in ((boards, False), (boards / "local", True)):
        for config_path in sorted(directory.glob("*/board.yaml")):
            board_dir = config_path.parent
            if (not is_local and board_dir.name == "local") or not config_path.is_file():
                continue
            discovered[board_dir.name] = BoardRef(board_dir.name, board_dir, config_path, is_local)
    return discovered


def select_board_name(cli_board: Optional[str] = None, repo_root: Optional[Path] = None) -> str:
    for candidate in (cli_board, os.environ.get("TBUSOS_BOARD")):
        if candidate and candidate.strip():
            return candidate.strip()
    root = repo_root if repo_root is not None else find_repo_root()
    try:
        with (root / ".tbusos-board").open(encoding="utf-8") as saved:
            for line in saved:
                if line.strip():
                    return line.strip()
    except FileNotFoundError:
        pass
    return "demo-armv7"


def _board_ref(board_name: str, repo_root: Path) -> BoardRef:
    boards = discover_boards(repo_root)
    if board_name not in boards:
        available = ", ".join(sorted(boards)) or "none"
        raise ValueError(f"Unknown board {board_name!r}. Available boards: {available}")
    return boards[board_name]


def save_default_board(repo_root: Path, board_name: str) -> Path:
    _board_ref(board_name, repo_root)
    path = repo_root.resolve() / ".tbusos-board"
    if path.is_symlink():
        raise ValueError(f"Default board file must not be a symlink: {path}")
    path.write_text(f"{board_name}\n", encoding="utf-8")
    return path


@dataclass
class KernelConfig:
    version: str = ""
    source_tarball: Optional[Path] = None
    source_url: Optional[str] = None
    defconfig: str = ""
    fragments: List[Path] = field(default_factory=list)
    dtb: Optional[str] = None
    build_perf: bool = False
    source_dir: Optional[Path] = None
    perf_make_flags: List[str] = field(default_factory=list)
    extra_make_args: List[str] = field(default_factory=list)
    external_modules: List[Dict[str, Any]] = field(default_factory=list)
    module_install_dir: str = "lib/modules"

    @property
    def tarball(self) -> Optional[Path]:
        return self.source_tarball


@dataclass
class RootfsConfig:
    mode: str = "busybox"
    ramdisk_cpio: Optional[Path] = None
    base_cpio: Optional[Path] = None
    overlay_dir: Optional[Path] = None
    busybox_binary: Optional[Path] = None
    prebuilt_initramfs: Optional[Path] = None
    prebuilt_data_ext4: Optional[Path] = None
    data_ext4_mb: int = 32
    data_skeleton_dirs: List[str] = field(default_factory=list)
    base_mount_dir: str = "base"
    lib_symlink_target: str = "base/lib"
    overlay_dirs: List[Path] = field(default_factory=list)
    inject_tools: Dict[str, Any] = field(default_factory=dict)

    @property
    def overlays(self) -> List[Path]:
        return self.overlay_dirs or ([self.overlay_dir] if self.overlay_dir else [])


@dataclass
class QemuPorts:
    gdb: int = 2345
    telnet: int = 2323
    ssh: int = 2222


@dataclass
class QemuConfig:
    machine: str = ""
    binary: str = "qemu-system-arm"
    cpu: Optional[str] = None
    memory_mb: int = 128
    smp: int = 1
    console: str = "ttyAMA0"
    cmdline: str = ""
    ports: QemuPorts = field(default_factory=QemuPorts)
    enable_9p: bool = False
    enable_virtio_serial: bool = False
    enable_gui: bool = False
    vnc_display: str = ":0"
    mtd_cmdline: str = ""
    docker_image: str = "tbusos:latest"
    extra_args: List[str] = field(default_factory=list)
    full_cmdline: str = ""
    serial_bridges: List[Dict[str, Any]] = field(default_factory=list)
    display_width: Optional[int] = None
    display_height: Optional[int] = None


@dataclass(frozen=True)
class WorkspacePaths:
    work_dir: Path
    linux_src_dir: Path
    kernel_build_dir: Path
    perf_build_dir: Path
    rootfs_staging_dir: Path
    data_staging_dir: Path
    out_dir: Path
    out_kernel_dir: Path
    out_rootfs_dir: Path
    out_debug_dir: Path
    out_debug_tools_dir: Path
    shared_dir: Path
    runtime_dir: Path
    mocks_runtime_dir: Path

    @classmethod
    def for_board(cls, repo_root: Path, name: str) -> WorkspacePaths:
        work_dir = repo_root / "work" / name
        out_dir = repo_root / "out" / name
        return cls(
            work_dir=work_dir,
            linux_src_dir=work_dir / "linux",
            kernel_build_dir=work_dir / "kernel-build",
            perf_build_dir=work_dir / "perf-build",
            rootfs_staging_dir=work_dir / "rootfs-staging",
            data_staging_dir=work_dir / "data-staging",
            out_dir=out_dir,
            out_kernel_dir=out_dir / "kernel",
            out_rootfs_dir=out_dir / "rootfs",
            out_debug_dir=out_dir / "debug",
            out_debug_tools_dir=out_dir / "debug" / "tools",
            shared_dir=out_dir / "shared",
            runtime_dir=out_dir / "runtime",
            mocks_runtime_dir=out_dir / "runtime" / "mocks",
        )


@dataclass
class BoardConfig:
    name: str
    description: str
    arch: str
    cross_compile: str
    repo_root: Path
    board_dir: Path
    config_path: Path
    is_local: bool
    kernel: KernelConfig
    rootfs: RootfsConfig
    qemu: QemuConfig
    paths: WorkspacePaths
    mocks_path: Optional[Path] = None
    hygiene_blocklist_path: Optional[Path] = None

    def to_dict(self) -> Dict[str, Any]:
        def json_value(value: Any) -> Any:
            if isinstance(value, Path):
                return str(value)
            if isinstance(value, dict):
                return {key: json_value(item) for key, item in value.items()}
            if isinstance(value, list):
                return [json_value(item) for item in value]
            return value

        return json_value(asdict(self))


def _mapping(value: Any, key: str) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be a mapping")
    return value


def load_board_config(board_name: Optional[str] = None, repo_root: Optional[Path] = None) -> BoardConfig:
    root = repo_root.resolve() if repo_root is not None else find_repo_root()
    ref = _board_ref(select_board_name(board_name, root), root)
    if yaml is None:
        raise ValueError("PyYAML is required to load board.yaml")
    try:
        raw = _mapping(yaml.safe_load(ref.config_path.read_text(encoding="utf-8")), "board.yaml")
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {ref.config_path}: {exc}") from exc

    def board_path(value: Any, key: str) -> Optional[Path]:
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} must be a path string")
        return resolve_path(value, ref.board_dir, root)

    def board_paths(values: Any, key: str) -> List[Path]:
        if not isinstance(values, list):
            raise ValueError(f"{key} must be a list of paths")
        paths = []
        for value in values:
            path = board_path(value, key)
            if path is None:
                raise ValueError(f"{key} entries must be nonempty paths")
            paths.append(path)
        return paths

    kernel = dict(_mapping(raw.get("kernel"), "kernel"))
    tarball = kernel.pop("tarball", None)
    kernel["source_tarball"] = board_path(kernel.get("source_tarball", tarball), "kernel.source_tarball")
    kernel["source_dir"] = board_path(kernel.get("source_dir"), "kernel.source_dir")
    kernel["fragments"] = board_paths(kernel.get("fragments", []), "kernel.fragments")
    modules_key = "kernel.external_modules"
    modules = kernel.get("external_modules", [])
    if not isinstance(modules, list):
        raise ValueError(f"{modules_key} must be a list")
    kernel["external_modules"] = []
    for index, entry in enumerate(modules):
        key = f"{modules_key}[{index}]"
        module = {"source_dir": entry} if isinstance(entry, str) else dict(_mapping(entry, key))
        source = board_path(module.get("source_dir"), f"{key}.source_dir")
        if source is None:
            raise ValueError(f"{key}.source_dir must be a nonempty path")
        if isinstance(entry, str):
            module["name"] = source.name
        if not isinstance(module.get("name"), str) or not module["name"]:
            raise ValueError(f"{key}.name must be a nonempty string")
        if not isinstance(module.get("extra_cflags", ""), str):
            raise ValueError(f"{key}.extra_cflags must be a string")
        module["source_dir"] = source
        module["include_dirs"] = board_paths(module.get("include_dirs", []), f"{key}.include_dirs")
        kernel["external_modules"].append(module)

    rootfs = dict(_mapping(raw.get("rootfs"), "rootfs"))
    for key in (
        "ramdisk_cpio",
        "base_cpio",
        "overlay_dir",
        "busybox_binary",
        "prebuilt_initramfs",
        "prebuilt_data_ext4",
    ):
        if key in rootfs:
            rootfs[key] = board_path(rootfs[key], f"rootfs.{key}")
    if "overlay_dirs" in rootfs:
        rootfs["overlay_dirs"] = board_paths(rootfs["overlay_dirs"], "rootfs.overlay_dirs")
    else:
        if "overlay_dir" not in rootfs and (ref.board_dir / "overlay").is_dir():
            rootfs["overlay_dir"] = ref.board_dir / "overlay"
        overlay_dir = rootfs.get("overlay_dir")
        if overlay_dir is not None:
            rootfs["overlay_dirs"] = [overlay_dir]

    inject_tools = dict(_mapping(rootfs.get("inject_tools"), "rootfs.inject_tools"))
    for name, value in inject_tools.items():
        if isinstance(value, str) and value != "auto":
            inject_tools[name] = board_path(value, f"rootfs.inject_tools.{name}")
    rootfs["inject_tools"] = inject_tools

    qemu = dict(_mapping(raw.get("qemu"), "qemu"))
    ports = _mapping(qemu.pop("ports", None), "qemu.ports")
    mocks_path = board_path(raw.get("mocks"), "mocks")
    if "mocks" in raw and mocks_path is None:
        raise ValueError("mocks must be a nonempty path")
    if "mocks" not in raw and (ref.board_dir / "mocks.yaml").is_file():
        mocks_path = ref.board_dir / "mocks.yaml"
    hygiene_blocklist_path = board_path(raw.get("hygiene_blocklist"), "hygiene_blocklist")
    if "hygiene_blocklist" not in raw and (ref.board_dir / "hygiene-blocklist.txt").is_file():
        hygiene_blocklist_path = ref.board_dir / "hygiene-blocklist.txt"

    try:
        return BoardConfig(
            name=raw.get("name", ""),
            description=raw.get("description", ""),
            arch=raw.get("arch", ""),
            cross_compile=raw.get("cross_compile", "arm-linux-gnueabi-"),
            repo_root=root,
            board_dir=ref.board_dir,
            config_path=ref.config_path,
            is_local=ref.is_local,
            kernel=KernelConfig(**kernel),
            rootfs=RootfsConfig(**rootfs),
            qemu=QemuConfig(ports=QemuPorts(**ports), **qemu),
            paths=WorkspacePaths.for_board(root, ref.name),
            mocks_path=mocks_path,
            hygiene_blocklist_path=hygiene_blocklist_path,
        )
    except TypeError as exc:
        raise ValueError(f"Invalid board configuration in {ref.config_path}: {exc}") from exc


def validate_board_config(cfg: BoardConfig) -> Dict[str, Any]:
    errors = []
    warnings = []
    for key, value in (("name", cfg.name), ("arch", cfg.arch), ("qemu.machine", cfg.qemu.machine)):
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{key} is required and must be a nonempty string")
    if isinstance(cfg.name, str) and cfg.name.strip() and cfg.name != cfg.board_dir.name:
        errors.append(f"name must match the board directory {cfg.board_dir.name!r}")

    for key, port in asdict(cfg.qemu.ports).items():
        if type(port) is not int or not 1 <= port <= 65535:
            errors.append(f"qemu.ports.{key} must be an integer in 1..65535 (got {port!r})")

    width, height = cfg.qemu.display_width, cfg.qemu.display_height
    if (width is None) != (height is None):
        errors.append("qemu.display_width and qemu.display_height must be set together")
    for key, value in (("display_width", width), ("display_height", height)):
        if value is not None and (type(value) is not int or value < 64):
            errors.append(f"qemu.{key} must be an integer >= 64 (got {value!r})")

    if cfg.mocks_path is not None:
        try:
            stub_schema.load_mocks_config(cfg.mocks_path, cfg.paths.mocks_runtime_dir)
        except ValueError as exc:
            errors.append(str(exc))

    for fragment in cfg.kernel.fragments:
        if not fragment.is_file():
            errors.append(f"Kernel fragment not found: {fragment}")

    if cfg.rootfs.mode not in ("cpio_merge", "busybox", "prebuilt"):
        errors.append(f"Unsupported rootfs.mode: {cfg.rootfs.mode!r}")
    if cfg.rootfs.mode == "cpio_merge":
        for key in ("ramdisk_cpio", "base_cpio"):
            path = getattr(cfg.rootfs, key)
            if path is None or not path.is_file():
                detail = f"file not found: {path}" if path is not None else "path is required"
                errors.append(f"rootfs.{key}: {detail}")
    if cfg.kernel.source_tarball is not None and not cfg.kernel.source_tarball.is_file():
        warnings.append(f"Kernel source archive not found: {cfg.kernel.source_tarball}")

    return {"ok": not errors, "board": cfg.name, "errors": errors, "warnings": warnings}


def kernel_source_input(cfg: BoardConfig) -> Optional[Path]:
    """Select the first usable tree or archive, without extracting anything."""
    source = cfg.kernel.source_dir
    if source is not None and source.is_dir() and (source / "Makefile").is_file():
        return source
    archive = cfg.kernel.source_tarball
    if archive is not None and archive.is_file():
        return archive
    cached = cfg.paths.linux_src_dir
    return cached if (cached / "Makefile").is_file() else None


def guest_executable(roots: List[Path], guest: str) -> Path:
    """Walk staging or ordered overlay layers, never following a host symlink."""
    if not guest.startswith("/") or "\x00" in guest:
        raise ValueError(f"Expected an absolute guest path: {guest!r}")
    # Each level contains only directories verified with lstat. Later layers
    # override files, but directories merge across layers.
    stack = [roots]
    pending = deque(guest.split("/"))
    hops = 0
    while pending:
        part = pending.popleft()
        if part in ("", "."):
            continue
        if part == "..":
            if len(stack) == 1:
                raise ValueError(f"{guest}: symlink escapes guest root")
            stack.pop()
            continue

        directories = []
        found = None
        for parent in stack[-1]:
            candidate = parent / part
            try:
                mode = candidate.lstat().st_mode
            except FileNotFoundError:
                continue
            found = candidate, mode
            if stat.S_ISDIR(mode):
                directories.append(candidate)
            else:
                directories.clear()
        if found is None:
            raise FileNotFoundError(f"{guest}: missing guest path component {part!r}")
        entry, mode = found
        if directories:
            stack.append(directories)
        elif stat.S_ISLNK(mode):
            hops += 1
            if hops > 40:
                raise ValueError(f"{guest}: too many symlinks (possible loop)")
            target = os.readlink(entry)
            if target.startswith("/"):
                stack = [roots]
            pending.extendleft(reversed(target.split("/")))
        elif pending:
            raise ValueError(f"{guest}: {part!r} is not a directory")
        elif not stat.S_ISREG(mode) or not mode & 0o111:
            raise ValueError(f"{guest}: expected an executable regular file")
        else:
            return entry
    raise ValueError(f"{guest}: points to a directory")


def doctor(cfg: BoardConfig) -> Dict[str, Any]:
    checks = []

    def record(name: str, status: str, detail: str, path: Optional[Path] = None) -> None:
        checks.append({
            "name": name,
            "status": status,
            "detail": detail,
            "path": str(path) if path is not None else None,
        })

    def tool(*commands: str, required: bool = True) -> Optional[str]:
        for command in commands:
            executable = shutil.which(command)
            if executable:
                record(commands[0], "ok", f"Found {command}", Path(executable))
                return executable
        record(commands[0], "error" if required else "warning", f"Not found in PATH: {' or '.join(commands)}")
        return None

    def input_file(name: str, path: Optional[Path]) -> None:
        if path is None:
            record(name, "error", "Path is required")
        elif path.is_file():
            record(name, "ok", "File exists", path)
        else:
            record(name, "error", "File not found", path)

    record(
        "python",
        "ok" if sys.version_info >= (3, 8) else "error",
        sys.version.split()[0],
        Path(sys.executable),
    )
    if yaml is None:
        record("pyyaml", "error", "PyYAML is unavailable")
    else:
        record("pyyaml", "ok", f"PyYAML {yaml.__version__}", Path(yaml.__file__))

    tool(f"{cfg.cross_compile}gcc")
    tool(f"{cfg.cross_compile}gdb", "gdb-multiarch", required=False)
    for command in ("make", "bison", "flex", "bc", "gzip"):
        tool(command)
    tool("cpio", required=False)
    tool("mke2fs", "mkfs.ext4")
    docker = tool("docker", required=False)
    tool(cfg.qemu.binary, required=docker is None)
    tool("qemu-arm-static", required=False)

    validation = validate_board_config(cfg)
    record(
        "board.yaml",
        "ok" if validation["ok"] else "error",
        "\n".join(validation["errors"]) or "Configuration validated",
        cfg.config_path,
    )
    source = kernel_source_input(cfg)
    kernel = cfg.kernel
    if source is not None:
        record("kernel.source", "ok", "Found kernel source", source)
    elif (kernel.defconfig or kernel.source_dir or kernel.source_tarball
          or kernel.build_perf or kernel.external_modules):
        record("kernel.source", "error", "Missing kernel source: provide kernel.source_dir with Makefile, "
               f"kernel.source_tarball or a cached tree at {cfg.paths.linux_src_dir}")
    if cfg.rootfs.mode == "busybox":
        binary = cfg.rootfs.busybox_binary
        if binary is not None:
            if binary.is_file() and binary.stat().st_mode & 0o111:
                record("rootfs.busybox_binary", "ok", "Found executable BusyBox", binary)
            else:
                record("rootfs.busybox_binary", "error", "BusyBox file missing or not executable", binary)
        else:
            try:
                shell = guest_executable(cfg.rootfs.overlays, "/bin/sh")
            except (OSError, ValueError) as exc:
                record("rootfs.busybox", "error", f"{exc}. Provide rootfs.busybox_binary or "
                       "an executable /bin/sh in rootfs.overlay_dirs")
            else:
                record("rootfs.busybox", "ok", "Found executable overlay /bin/sh", shell)
    elif cfg.rootfs.busybox_binary is not None:
        input_file("rootfs.busybox_binary", cfg.rootfs.busybox_binary)
    for fragment in cfg.kernel.fragments:
        input_file("kernel.fragments", fragment)
    for key in ("ramdisk_cpio", "base_cpio", "prebuilt_initramfs", "prebuilt_data_ext4"):
        path = getattr(cfg.rootfs, key)
        if path is not None or (cfg.rootfs.mode == "cpio_merge" and key in ("ramdisk_cpio", "base_cpio")):
            input_file(f"rootfs.{key}", path)

    return {"ok": all(check["status"] != "error" for check in checks), "board": cfg.name, "checks": checks}
