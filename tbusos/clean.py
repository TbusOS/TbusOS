from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict

from .config import BoardConfig


def _check_target(path: Path, base: Path) -> None:
    try:
        target = path.resolve()
        parent = path.parent.resolve()
        real_base = base.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot resolve cleanup path: {path}") from exc
    # A symlink at the target can be unlinked. A symlink above it would
    # redirect cleanup into another directory.
    if base != real_base or path.parent != parent or real_base not in target.parents:
        raise ValueError(f"Unsafe cleanup path {path}: expected a child of {base}")


def clean_board(cfg: BoardConfig, all_files: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    """Clean generated board files, or report the existing targets in a dry run."""
    root = cfg.repo_root.resolve()
    paths = cfg.paths
    work_dirs = [paths.work_dir] if all_files else [
        paths.kernel_build_dir,
        paths.perf_build_dir,
        paths.rootfs_staging_dir,
        paths.data_staging_dir,
    ]
    targets = [(paths.out_dir, root / "out")]
    targets.extend((path, root / "work") for path in work_dirs)
    for path, base in targets:
        _check_target(path, base)

    removed = []
    for path, _ in targets:
        is_link = path.is_symlink()
        if not is_link and not path.exists():
            continue
        if not dry_run:
            if is_link or not path.is_dir():
                path.unlink()
            else:
                shutil.rmtree(path)
        removed.append(str(path))

    linux_src = paths.linux_src_dir
    preserved = []
    if not all_files and (linux_src.exists() or linux_src.is_symlink()):
        preserved.append(str(linux_src))
    return {
        "board": cfg.name,
        "all": all_files,
        "dry_run": dry_run,
        "removed": removed,
        "preserved": preserved,
    }
