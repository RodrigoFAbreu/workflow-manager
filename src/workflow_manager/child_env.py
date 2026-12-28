"""The environment the Manager gives to every program it starts.

Git and the release's script run with the target as their folder. So a target would
supply the `git`, `gh` or `zstd` that is run on it, or say which repository Git reads,
if the caller's `PATH` and `GIT_*` variables reached them whole. `programs` holds the
rule; here is what the Manager applies it to.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import programs


def target_folders(target: Path) -> list[str]:
    """The folders no program is taken from: every checkout of the repositories that
    hold `target`, and `target` itself. The home folder is never one of them."""
    folders = programs.repository_folders(target)
    own = os.path.realpath(target)
    if own not in folders and own != programs.home_folder():
        folders.append(own)
    return folders


def child_env(target: Path) -> dict[str, str]:
    """This process's environment for a program that works on `target`: `PATH` with only
    the entries that are absolute and lead outside `target_folders`, and of the `GIT_*`
    variables those of `programs.kept_environment`. When no entry is left, no program is
    found; a missing `PATH` stays missing, which means the system's default."""
    env = programs.kept_environment()
    if "PATH" in env:
        env["PATH"] = programs.trusted_path(env["PATH"], target_folders(target))
    return env


def git_start(target: Path) -> dict:
    """The keyword arguments with which `subprocess` starts `git` on `target`: `env`,
    which is `child_env`, and `executable` when `PATH` first finds a `git` that is a
    link into the target."""
    return programs.start_options("git", target_folders(target))
