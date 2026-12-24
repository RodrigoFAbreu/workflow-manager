"""The environment the Manager gives to every program it starts.

A `PATH` entry that is empty or relative names a folder below the current
directory, and Git and the release's script run with the target as theirs. So
such an entry, or one that leads into the target, would let a repository supply
the `git`, `gh` or `zstd` that is run on it.
"""

from __future__ import annotations

import os
from pathlib import Path

#: The `PATH` that finds nothing. An empty one means the current directory.
NOWHERE = "/nonexistent"


def _inside(entry: str, target: Path) -> bool:
    """Whether `entry` is the target or below it once links and `..` are
    resolved. The same file and not the same name: some file systems ignore case."""
    root = os.path.realpath(target)
    place = Path(os.path.realpath(entry))
    for folder in (place, *place.parents):
        try:
            if str(folder) == root or os.path.samefile(folder, root):
                return True
        except OSError:
            pass
    return False


def child_env(target: Path) -> dict[str, str]:
    """This process's environment, with only the `PATH` entries that are absolute
    and lead outside `target`. When none is left, no program is found; a missing
    `PATH` stays missing, which means the system's default."""
    env = dict(os.environ)
    if "PATH" in env:
        entries = [entry for entry in env["PATH"].split(os.pathsep)
                   if os.path.isabs(entry) and not _inside(entry, target)]
        env["PATH"] = os.pathsep.join(entries) or NOWHERE
    return env
