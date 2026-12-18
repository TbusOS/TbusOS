from __future__ import annotations

from .config import (
    BoardConfig,
    BoardRef,
    KernelConfig,
    QemuConfig,
    QemuPorts,
    RootfsConfig,
    WorkspacePaths,
    discover_boards,
    doctor,
    find_git_main_root,
    find_repo_root,
    load_board_config,
    resolve_path,
    save_default_board,
    select_board_name,
    validate_board_config,
)

__version__ = "2.0.0"

__all__ = [
    "__version__",
    "BoardConfig",
    "BoardRef",
    "KernelConfig",
    "QemuConfig",
    "QemuPorts",
    "RootfsConfig",
    "WorkspacePaths",
    "discover_boards",
    "doctor",
    "find_git_main_root",
    "find_repo_root",
    "load_board_config",
    "resolve_path",
    "save_default_board",
    "select_board_name",
    "validate_board_config",
]
