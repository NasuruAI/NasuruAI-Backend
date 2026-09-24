"""Turn on the repository's versioned git hooks (``.githooks/``) in a checkout.

Git never runs hooks it got from a clone until ``core.hooksPath`` points at
them. This sets it the first time ``manage.py`` runs in a developer checkout, so
a fresh clone or fork checks its commits without anyone remembering a setup
step. It does nothing in the Docker image (no ``.git``), in CI, or when the
checkout already chose a hooks path of its own.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

HOOKS_DIR = ".githooks"


def ensure_hooks(repo: Path) -> None:
    if os.environ.get("CI") or not (repo / ".git").exists() or not (repo / HOOKS_DIR).is_dir():
        return
    git = shutil.which("git")
    if git is None:
        return
    try:
        current = subprocess.run(  # noqa: S603 - fixed argv, git found on PATH
            [git, "-C", str(repo), "config", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        if current:
            return  # already on, or deliberately pointed elsewhere
        subprocess.run(  # noqa: S603 - fixed argv, git found on PATH
            [git, "-C", str(repo), "config", "core.hooksPath", HOOKS_DIR], check=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return  # never let hook setup stop a management command
