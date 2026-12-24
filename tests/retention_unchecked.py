"""The Manager with the repository's own retention script in place of the release's.

For the suites that put a stub there to give a command answers of their choice.
`TestOnlyTheReleasesCopyRuns` holds what the unpatched program does.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from unittest import mock

import support  # noqa: F401 -- puts src/ on the path
from workflow_manager import cli, retention


def own(target) -> Path:
    """The path of the repository's own script."""
    return Path(target).resolve() / retention.SCRIPT


def fetch(target) -> retention.Outcome:
    return retention.fetch(target, own(target))


def patched():
    return mock.patch.object(cli, "_release_script",
                             lambda args, *_: contextlib.nullcontext(own(args.target)))


if __name__ == "__main__":
    with patched():
        raise SystemExit(cli.main())
