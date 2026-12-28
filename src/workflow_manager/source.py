"""Where Workflow releases come from: source, pins and a verified cache
(`D-Release-Source`, `D-Pins`, `D-Release-Cache`).

A published release is a package (`package.py`) fetched from a *source* -- a
URL template or a local directory -- and accepted only when it matches its
*pin* in `published_releases.json`, the trust root the Manager ships with.
Accepted packages are kept, extracted, in a *cache* shared by every Manager
invocation on the machine. The cache is not trusted: every hit is checked
against the pin again, and every use goes through a private snapshot taken
and checked under the entry's lock, so nothing installed is ever read from a
shared path that could change after it was checked.

A local release directory (`--release-dir`, the `--manager-root` alias and
the checkout fallback) goes through `local_release`, which applies the same
pin to it when its version is published, and treats it as an unpublished
release in development when it is not.

A version with no pin can still be installed (`D-Trust`, `D-Discover`): its
*derived* pin comes from the `SHA256SUMS` the source serves, the cache records
which source that was (`SOURCE`), and the installation record says the release
was `discovered`. `--pinned-only` (or `WORKFLOW_MANAGER_PINNED_ONLY=1`) restores
the rule that a pin is the only door.
"""

from __future__ import annotations

import atexit
import errno
import fcntl
import hashlib
import http.client
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .install import InstallError
from .package import (
    MANIFEST_NAME,
    SUMS_NAME,
    archive_name,
    extract_package,
    file_sha256,
    manifest_asset_name,
)
from .release import Release, ReleaseIntegrityError, _version_key

PINS_PATH = Path(__file__).with_name("published_releases.json")
PINS_SCHEMA_VERSION = 1

SOURCE_ENV = "WORKFLOW_MANAGER_RELEASE_SOURCE"
CACHE_ENV = "WORKFLOW_MANAGER_RELEASE_CACHE"
DEFAULT_SOURCE = "https://github.com/RodrigoFAbreu/workflow/releases/download/v{version}/"
PINNED_ONLY_ENV = "WORKFLOW_MANAGER_PINNED_ONLY"
#: The default source's releases listing; `{repository}` comes from the pin file.
GITHUB_LISTING_URL = "https://api.github.com/repos/{repository}/releases?per_page=100"
#: A listing of exactly this many releases may be truncated (one page is read).
LISTING_PAGE_SIZE = 100

FETCH_TIMEOUT_SECONDS = 60
MAX_ASSET_BYTES = 64 * 1024 * 1024
MAX_REDIRECTS = 5
#: What a failed fetch raises. A broken answer is an `HTTPException`, which is no `OSError`.
FETCH_ERRORS = (OSError, ValueError, http.client.HTTPException)
LOOPBACK_HOSTS = ("localhost",)

#: Per request, and for all of one command's choosing walk (3.2).
DISCOVERY_TIMEOUT_SECONDS = 8
DISCOVERY_DEADLINE_SECONDS = 20
MAX_LISTING_BYTES = 8 * 1024 * 1024
MAX_SUMS_BYTES = 1024 * 1024
MAX_MANIFEST_ASSET_BYTES = 16 * 1024 * 1024

COMPLETE_NAME = "complete"
TREE_NAME = "tree"
SOURCE_NAME = "SOURCE"

TRUST_PINNED = "pinned"
TRUST_DISCOVERED = "discovered"
#: `ReleaseUnavailableError.kind`s that mean "the bytes could not be had" (as
#: against "they were wrong"): a candidate with one of these is skipped.
AVAILABILITY_KINDS = ("fetch-url", "fetch-directory", "source-response")

_HEX64 = re.compile(r"[0-9a-f]{64}")
_STRICT_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_STRICT_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def pinned_only(flag: bool = False, environ=None) -> bool:
    """`--pinned-only`, else `WORKFLOW_MANAGER_PINNED_ONLY` set to a true value."""
    environ = os.environ if environ is None else environ
    return bool(flag) or environ.get(PINNED_ONLY_ENV, "").strip().lower() in ("1", "true", "yes")


def is_strict_version(text) -> bool:
    return isinstance(text, str) and _STRICT_VERSION.fullmatch(text) is not None


class ReleaseNotPublishedError(InstallError):
    """The version has no pin, so no package of it can be installed.

    `kind` is `none-pinned` (the Manager pins nothing), `unpinned` or
    `not-a-version` (the name is not `X.Y.Z`). `origin` says where a
    `not-a-version` name came from: `option` (typed, or a pin lookup) or
    `record` (the target's installation record)."""

    def __init__(self, message: str = "", *, kind: str | None = None, origin: str = "option"):
        super().__init__(message)
        self.kind, self.origin = kind, origin


def not_a_version(version, *, origin: str = "option") -> ReleaseNotPublishedError:
    """The refusal of a release name that is not `X.Y.Z` (it never becomes a path)."""
    if origin == "record" and version is None:
        message = ("the installation record has no workflow_version (it is null), "
                   "which is not a version: a release is named X.Y.Z")
    else:
        what = "the installation record names" if origin == "record" else "release"
        glue = ", which" if origin == "record" else ""
        message = f"{what} {version!r}{glue} is not a version: a release is named X.Y.Z"
    return ReleaseNotPublishedError(
        message,
        kind="not-a-version", origin=origin)


class ReleaseUnavailableError(InstallError):
    """The package could not be fetched, and nothing usable is cached.

    `kind` names the cause for `advice`; `version` and `source` are the facts
    its step quotes (the release asked for, the source directory)."""

    def __init__(self, message: str = "", *, kind: str | None = None,
                 version: str | None = None, source: str | None = None):
        super().__init__(message)
        self.kind, self.version, self.source = kind, version, source


class ReleaseFloorError(InstallError):
    """A bare `update` (or `doctor`) found no usable release at or above the
    installed one (3.2). `installed` is the floor, always set. `kind` is:

    * `offline`: the source could not be read; `version` and `needs` are unset;
    * `archive`: a candidate's archive could not be fetched; `version` is that
      release;
    * `manager`: the newest candidate needs a newer Manager; `version` is that
      release and `needs` the Manager version it asks for;
    * `none-at-floor`: the source was read and holds nothing at or above the
      floor; `version` and `needs` are unset;
    * `pinned-only`: `--pinned-only` offers only the pins and the newest is below
      the floor; `version` and `needs` are unset."""

    def __init__(self, message: str = "", *, kind: str | None = None,
                 installed: str | None = None, version: str | None = None,
                 needs: str | None = None):
        super().__init__(message)
        self.kind, self.installed, self.version, self.needs = kind, installed, version, needs


class ReleaseIncompatibleError(InstallError):
    """The release's manifest says it needs a newer Manager than this one
    (`min_manager_version`, 3.4). Chosen explicitly it is refused; a bare
    `update` or `bootstrap` skips it (`needs` is what the skipped release asks)."""

    def __init__(self, message: str = "", *, version: str | None = None,
                 needs: str | None = None, manager: str | None = None):
        super().__init__(message)
        self.version, self.needs, self.manager = version, needs, manager


def incompatible(version: str, needs: str, manager: str | None) -> ReleaseIncompatibleError:
    return ReleaseIncompatibleError(
        f"Workflow {version} needs workflow-manager {needs} or newer; this is {manager or 'unknown'}",
        version=version, needs=needs, manager=manager)


def _log(message: str) -> None:
    print(f"workflow-manager: {message}", file=sys.stderr)


_LOGGED_ONCE: set[str] = set()


def _log_once(message: str) -> None:
    """`_log`, but an identical message prints once until `reset_logged_once`."""
    if message not in _LOGGED_ONCE:
        _LOGGED_ONCE.add(message)
        _log(message)


def reset_logged_once() -> None:
    """Forget what `_log_once` printed (each CLI invocation starts afresh)."""
    _LOGGED_ONCE.clear()


# ---------------------------------------------------------------------------
# Pins
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Pin:
    version: str
    archive: str
    sha256: str
    manifest_sha256: str


@dataclass(frozen=True)
class Pins:
    repository: str
    releases: dict[str, Pin]

    def get(self, version: str) -> Pin | None:
        return self.releases.get(version)

    def versions(self) -> list[str]:
        """Every pinned version, oldest first."""
        return sorted(self.releases, key=_version_key)

    def source_record(self, version: str) -> dict:
        """The installation record's `source` for bytes bound to this pin."""
        pin = self.releases[version]
        return {"kind": "package", "repository": self.repository,
                "archive": pin.archive, "sha256": pin.sha256}


def load_pins(path: Path = PINS_PATH) -> Pins:
    """The pin file, checked for shape. A malformed one is refused: it is the
    trust root, so guessing what it meant would defeat it."""
    path = Path(path)
    try:
        data = json.loads(path.read_text())
        if data["schema_version"] != PINS_SCHEMA_VERSION:
            raise ValueError(f"schema_version {data['schema_version']!r}")
        repository = data["repository"]
        if not isinstance(repository, str) or not repository:
            raise ValueError("repository is not a name")
        releases = {}
        for version, entry in data["releases"].items():
            pin = Pin(version=version, archive=entry["archive"], sha256=entry["sha256"],
                      manifest_sha256=entry["manifest_sha256"])
            if pin.archive != archive_name(version):
                raise ValueError(f"{version}: archive {pin.archive!r}")
            for digest in (pin.sha256, pin.manifest_sha256):
                if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
                    raise ValueError(f"{version}: digest {digest!r}")
            releases[version] = pin
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ReleaseIntegrityError(f"the pin file {path} is malformed: {exc}",
                                    kind="pin-file") from exc
    return Pins(repository=repository, releases=releases)


# ---------------------------------------------------------------------------
# Source
# ---------------------------------------------------------------------------


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_url(url: str) -> None:
    """`https://`, `file://`, or `http://` to a loopback host; nothing else."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "file" and "%" in parts.netloc.rpartition("@")[2]:
        raise ReleaseUnavailableError(
            f"refusing release source {url!r}: the host holds an escaped character")
    if parts.scheme in ("https", "file"):
        return
    if parts.scheme == "http" and _is_loopback(parts.hostname):
        return
    raise ReleaseUnavailableError(
        f"refusing release source {url!r}: use https://, file://, or http:// to a loopback host")


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """At most `MAX_REDIRECTS`, to any host, never to a weaker scheme."""

    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url).scheme
        new = urllib.parse.urlsplit(newurl).scheme
        if old == "https" and new != "https":
            raise ReleaseUnavailableError(
                f"refusing redirect from {req.full_url} to {newurl}: it drops https",
                kind="source-response")
        _check_url(newurl)
        if fp is not None:
            fp.close()   # the base class would read the body of the answer, however long
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(*handlers) -> urllib.request.OpenerDirector:
    """An opener with this module's redirects and the proxies of the environment, but none
    for a `file:` address, which is read from the disk."""
    proxies = {scheme: proxy for scheme, proxy in urllib.request.getproxies().items()
               if scheme != "file"}
    return urllib.request.build_opener(
        _RedirectHandler, urllib.request.ProxyHandler(proxies), *handlers)


class ReleaseSource:
    """A URL template with a `{version}` field, or a local directory holding
    `<version>/` subdirectories with the three assets."""

    def __init__(self, value: str):
        self.value = value
        if "://" in value:
            if "{version}" not in value:
                raise ReleaseUnavailableError(
                    f"release source {value!r} has no {{version}} field",
                    kind="no-version-field")
            _check_url(value)
            self.directory = None
        else:
            self.directory = Path(value)

    @classmethod
    def select(cls, option: str | None = None, environ=None) -> ReleaseSource:
        """`--release-source`, else the environment, else the default."""
        environ = os.environ if environ is None else environ
        return cls(option or environ.get(SOURCE_ENV) or DEFAULT_SOURCE)

    def location(self, version: str, name: str) -> str:
        if not is_strict_version(version):
            # A version becomes a path or a URL here: only X.Y.Z does.
            raise not_a_version(version)
        if self.directory is not None:
            return str(self.directory / version / name)
        base = self.value.replace("{version}", urllib.parse.quote(version, safe=""))
        return base.rstrip("/") + "/" + urllib.parse.quote(name)

    def fetch(self, version: str, name: str, dest: Path) -> None:
        """Copy one asset to `dest`, capped at `MAX_ASSET_BYTES`. Any failure
        to obtain it is `ReleaseUnavailableError`."""
        where = self.location(version, name)
        try:
            if self.directory is not None:
                with open(where, "rb") as stream:
                    _copy_capped(stream, dest, where)
                return
            with _opener().open(where, timeout=FETCH_TIMEOUT_SECONDS) as stream:
                _copy_capped(stream, dest, where)
        except ReleaseUnavailableError:
            raise
        except FETCH_ERRORS as exc:
            raise ReleaseUnavailableError(
                f"cannot fetch {where}: {exc}",
                kind="fetch-directory" if self.directory is not None else "fetch-url",
                version=version,
                source=str(self.directory) if self.directory is not None else self.value,
            ) from exc


    # -- discovery (in memory, size-capped, one shared deadline) -------------

    def identity(self, repository: str) -> str:
        """Which source served bytes: `github:<repository>` for the default,
        `dir:<path>` for a directory, `template:<url>` for another template."""
        if self.directory is not None:
            return "dir:" + os.path.abspath(self.directory)
        if self.value == DEFAULT_SOURCE:
            return f"github:{repository}"
        return f"template:{self.value}"

    def read(self, version: str, name: str, cap: int, deadline: Deadline | None = None) -> bytes:
        """One asset held in memory, at most `cap` bytes. Writes nothing."""
        where = self.location(version, name)
        kind, source = (("fetch-directory", str(self.directory)) if self.directory is not None
                        else ("fetch-url", self.value))
        try:
            if self.directory is not None:
                with open(where, "rb") as stream:
                    return _read_capped(stream, cap, where, deadline)
            return _http_read(where, cap, deadline)
        except (ReleaseUnavailableError, DiscoveryFailure):
            raise
        except FETCH_ERRORS as exc:
            raise ReleaseUnavailableError(f"cannot fetch {where}: {exc}", kind=kind,
                                          version=version, source=source) from exc

    def listing(self, repository: str, deadline: Deadline) -> Listing | None:
        """The versions the source says exist, or None when it has no listing
        (a URL template). A failure to list is `DiscoveryFailure`."""
        if self.directory is not None:
            return _list_directory(self.directory)
        if self.value != DEFAULT_SOURCE:
            return None
        url = GITHUB_LISTING_URL.format(repository=urllib.parse.quote(repository, safe="/"))
        try:
            raw = _http_read(url, MAX_LISTING_BYTES, deadline,
                             headers={"Accept": "application/vnd.github+json"})
        except ReleaseUnavailableError as exc:
            raise DiscoveryFailure(str(exc)) from exc
        return parse_github_listing(raw)

    def inspect(self, version: str, deadline: Deadline | None = None) -> Candidate:
        """Read a version's `SHA256SUMS` and manifest asset and check them
        against each other; a `Candidate` is not yet installed or trusted."""
        sums = self.read(version, SUMS_NAME, MAX_SUMS_BYTES, deadline)
        pin = derive_pin(version, sums.decode("utf-8", "replace"))
        manifest = self.read(version, manifest_asset_name(version), MAX_MANIFEST_ASSET_BYTES,
                             deadline)
        actual = hashlib.sha256(manifest).hexdigest()
        if actual != pin.manifest_sha256:
            raise ReleaseIntegrityError(
                f"release {version}'s manifest asset has digest {actual}, {SUMS_NAME} lists "
                f"{pin.manifest_sha256}", kind="digest")
        try:
            named = json.loads(manifest)["workflow_version"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ReleaseIntegrityError(
                f"release {version}'s manifest asset is malformed: {exc}",
                kind="manifest-shape") from exc
        if named != version:
            raise ReleaseIntegrityError(
                f"release {version}'s manifest asset names release {named!r}",
                kind="manifest-shape")
        return Candidate(version, pin, manifest)


class DiscoveryFailure(Exception):
    """Discovery could not look: offline, a stalled server, a malformed or
    oversize listing. `expired` marks the shared deadline running out."""

    def __init__(self, reason: str, *, expired: bool = False):
        super().__init__(reason)
        self.reason, self.expired = reason, expired


class Deadline:
    """One command's choosing walk shares this much time (3.2)."""

    def __init__(self, seconds: float | None = None, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._end = clock() + (DISCOVERY_DEADLINE_SECONDS if seconds is None else seconds)

    def remaining(self) -> float:
        return self._end - self._clock()

    def timeout(self) -> float:
        """The next request's timeout: the smaller of the per-request bound
        and what remains. `DiscoveryFailure` once nothing remains."""
        left = self.remaining()
        if left <= 0:
            raise DiscoveryFailure("the discovery time limit passed", expired=True)
        return min(DISCOVERY_TIMEOUT_SECONDS, left)


@dataclass(frozen=True)
class Listing:
    """What a source says it publishes. `complete` is false when the listing
    may be truncated; `rejected` maps a version that looked like a release but
    failed a rule (not immutable, assets missing) to why."""
    versions: tuple[str, ...]
    complete: bool = True
    rejected: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Candidate:
    version: str
    pin: Pin
    manifest: bytes


def _read_capped(stream, cap: int, where: str, deadline: Deadline | None) -> bytes:
    chunks, total = [], 0
    # read1 returns after one socket read, so the deadline below is checked as
    # often as bytes arrive; read(n) would block until n bytes or the end.
    read = getattr(stream, "read1", stream.read)
    while chunk := read(1 << 16):
        total += len(chunk)
        if total > cap:
            raise ReleaseUnavailableError(f"{where} is larger than {cap} bytes",
                                          kind="source-response")
        chunks.append(chunk)
        if deadline is not None:
            deadline.timeout()
    return b"".join(chunks)


def _http_read(where: str, cap: int, deadline: Deadline | None, headers=None) -> bytes:
    timeout = deadline.timeout() if deadline is not None else FETCH_TIMEOUT_SECONDS
    _check_url(where)
    return _http_fetch(where, cap, deadline, headers, timeout)


class _Bounded:
    """A connected socket whose every send and receive is clamped to the time
    the `Deadline` has left, so no single operation outlasts it. `makefile`
    counts its readers as `socket.socket` does: `urllib` closes the connection
    after the response headers while the body still reads from it."""

    def __init__(self, sock, deadline: Deadline):
        self._sock, self._deadline = sock, deadline
        self._io_refs, self._closed = 0, False

    def _clamp(self) -> None:
        self._sock.settimeout(self._deadline.timeout())

    def sendall(self, data, *args):
        self._clamp()
        return self._sock.sendall(data, *args)

    def recv_into(self, buffer, *args):
        self._clamp()
        return self._sock.recv_into(buffer, *args)

    def fileno(self):
        return self._sock.fileno()

    def setsockopt(self, *args):
        return self._sock.setsockopt(*args)

    def makefile(self, mode="rb", buffering=-1):
        # Reading only, over this wrapper and never the real socket: the reads
        # must meet the clamp (`http.client` asks for nothing else).
        if mode != "rb":
            raise ValueError(f"invalid mode {mode!r}")
        self._io_refs += 1
        raw = socket.SocketIO(self, "r")
        return raw if buffering == 0 else io.BufferedReader(raw)

    def _decref_socketios(self) -> None:
        if self._io_refs > 0:
            self._io_refs -= 1
        if self._closed:
            self.close()

    def _real_close(self) -> None:
        self._sock.close()

    def close(self) -> None:
        self._closed = True
        if self._io_refs <= 0:
            self._real_close()


def _bounded_connector(deadline: Deadline):
    """`socket.create_connection` with each attempt's timeout the time left, so
    several addresses cannot multiply the per-request bound past the deadline.
    Every socket it does not return is closed."""

    def connect(address, timeout=None, source_address=None):
        host, port = address
        last = None
        for family, kind, proto, _, target in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
            attempt = deadline.timeout()
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(attempt)
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                return sock
            except OSError as exc:
                last = exc
                if sock is not None:
                    sock.close()
            except BaseException:
                if sock is not None:
                    sock.close()
                raise
        raise last if last is not None else OSError("getaddrinfo returned no addresses")

    return connect


class _BoundedConnectionMixin:
    """`connect()` owned here: the base one reads a proxy's `CONNECT` reply and
    runs the TLS handshake before any wrapper could exist. Whatever fails after
    the socket exists closes it, whether or not the caller closes the connection."""

    _tls = False

    def __init__(self, *args, deadline: Deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        self._create_connection = _bounded_connector(deadline)

    def connect(self):
        sys.audit("http.client.connect", self, self.host, self.port)
        raw = self._create_connection((self.host, self.port), self.timeout, self.source_address)
        bounded = self.sock = _Bounded(raw, self._deadline)
        try:
            try:
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError as exc:
                if exc.errno != errno.ENOPROTOOPT:   # as the base: not every OS has it
                    raise
            if self._tunnel_host:
                self._tunnel()
            if self._tls:
                # The time left now, after the connect and any tunnel work.
                self.sock = raw
                raw.settimeout(self._deadline.timeout())
                name = self._tunnel_host if self._tunnel_host else self.host
                self.sock = _Bounded(self._context.wrap_socket(raw, server_hostname=name),
                                     self._deadline)
        except BaseException:
            # `_tunnel` closes the connection itself on a refusal: sock is then None,
            # and on 3.11 its unread reply keeps the wrapper open. No reader can
            # outlive a failed `connect()`, so the wrapper is closed outright.
            current, self.sock = self.sock, None
            bounded._real_close()
            if current is not None and current is not bounded:
                current.close()
            raise


class _BoundedHTTPConnection(_BoundedConnectionMixin, http.client.HTTPConnection):
    pass


class _BoundedHTTPSConnection(_BoundedConnectionMixin, http.client.HTTPSConnection):
    _tls = True


class _BoundedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, deadline: Deadline):
        super().__init__()
        self._deadline = deadline

    def http_open(self, req):
        return self.do_open(
            lambda *a, **k: _BoundedHTTPConnection(*a, deadline=self._deadline, **k), req)


class _BoundedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, deadline: Deadline):
        super().__init__()
        self._deadline = deadline

    def https_open(self, req):
        return self.do_open(
            lambda *a, **k: _BoundedHTTPSConnection(*a, deadline=self._deadline, **k), req,
            context=self._context)


def _http_fetch(where: str, cap: int, deadline: Deadline | None, headers, timeout: float) -> bytes:
    # The socket timeout bounds one operation, not the request: with a deadline
    # every operation on the connection is clamped to the time left instead.
    handlers = [] if deadline is None else [_BoundedHTTPHandler(deadline),
                                            _BoundedHTTPSHandler(deadline)]
    opener = _opener(*handlers)
    request = urllib.request.Request(where, headers=headers or {})
    try:
        with opener.open(request, timeout=timeout) as stream:
            return _read_capped(stream, cap, where, deadline)
    except FETCH_ERRORS as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()          # it holds the response, and so the socket, as long as it lives
        if deadline is not None and deadline.remaining() <= 0:
            raise DiscoveryFailure("the discovery time limit passed", expired=True) from exc
        raise ReleaseUnavailableError(f"cannot fetch {where}: {exc}", kind="fetch-url",
                                      source=where) from exc


def _list_directory(directory: Path) -> Listing:
    try:
        names = sorted(os.listdir(directory))
    except OSError as exc:
        raise DiscoveryFailure(f"cannot read {directory}: {exc}") from exc
    versions = []
    for name in names:
        if not is_strict_version(name):
            continue
        folder = Path(directory) / name
        wanted = (SUMS_NAME, archive_name(name), manifest_asset_name(name))
        if folder.is_dir() and all((folder / asset).is_file() for asset in wanted):
            versions.append(name)
    return Listing(tuple(sorted(versions, key=_version_key)))


def parse_github_listing(raw: bytes) -> Listing:
    """The candidates in a GitHub releases listing: not a draft or prerelease,
    a `vMAJOR.MINOR.PATCH` tag, the three assets, and `immutable: true` (the
    field's absence is a failure). A listing of exactly one page may be
    truncated. A malformed one is `DiscoveryFailure`."""
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise DiscoveryFailure(f"the releases listing is not JSON: {exc}") from exc
    if not isinstance(data, list):
        raise DiscoveryFailure("the releases listing is not a list")
    versions, rejected = [], {}
    for item in data:
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
            continue
        tag = item.get("tag_name")
        if not isinstance(tag, str) or _STRICT_TAG.fullmatch(tag) is None:
            continue
        version = tag[1:]
        assets = item.get("assets")
        names = {a.get("name") for a in assets if isinstance(a, dict)} \
            if isinstance(assets, list) else set()
        wanted = {SUMS_NAME, archive_name(version), manifest_asset_name(version)}
        if not wanted <= names:
            rejected[version] = "it does not list its three assets"
        elif item.get("immutable") is not True:
            rejected[version] = "it is not marked immutable"
        elif version not in versions:
            versions.append(version)
    return Listing(tuple(sorted(versions, key=_version_key)),
                   complete=len(data) < LISTING_PAGE_SIZE, rejected=rejected)


def derive_pin(version: str, sums_text: str) -> Pin:
    """The pin a release's own `SHA256SUMS` gives: it must list exactly the
    archive and the manifest asset, each with a well-formed digest."""
    sums = _parse_sums_text(sums_text, SUMS_NAME)
    archive, manifest = archive_name(version), manifest_asset_name(version)
    if set(sums) != {archive, manifest}:
        raise ReleaseIntegrityError(
            f"release {version}'s {SUMS_NAME} lists {sorted(sums)}, not exactly "
            f"{archive} and {manifest}", kind="digest")
    return Pin(version=version, archive=archive, sha256=sums[archive],
               manifest_sha256=sums[manifest])


def _copy_capped(stream, dest: Path, where: str) -> None:
    total = 0
    with open(dest, "wb") as out:
        while chunk := stream.read(1 << 20):
            total += len(chunk)
            if total > MAX_ASSET_BYTES:
                raise ReleaseUnavailableError(
                    f"{where} is larger than {MAX_ASSET_BYTES} bytes", kind="source-response")
            out.write(chunk)


def _parse_sums_text(text: str, name: str) -> dict[str, str]:
    sums = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line)
        if match is None:
            raise ReleaseIntegrityError(f"{name} has a malformed line {line!r}", kind="digest")
        if match.group(2) in sums:
            raise ReleaseIntegrityError(f"{name} lists {match.group(2)} twice", kind="digest")
        sums[match.group(2)] = match.group(1)
    return sums


def _parse_sums(path: Path) -> dict[str, str]:
    return _parse_sums_text(path.read_text("utf-8", "replace"), path.name)


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------


class SnapshotRelease(Release):
    """A `Release` read from a private copy that this invocation owns.

    `source` is the installation record's `source` for these bytes. The copy
    is removed by `close()` (or leaving the `with` block), and at interpreter
    exit as a backstop.
    """

    def __init__(self, root: Path, source: dict):
        super().__init__(root)
        self.source = source
        atexit.register(self.close)

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        atexit.unregister(self.close)

    def __enter__(self) -> SnapshotRelease:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _copy_snapshot(tree: Path, dir: Path | None = None) -> Path:
    """The manifest-enumerated files of `tree`, copied into a fresh private
    directory with the modes the manifest records. The manifest is read from
    the copy, so the files copied are the ones the copied manifest names.

    `dir` is the parent of the fresh directory. The default is `tempfile`'s own
    choice; the read-only commands pass one they validated, so no probe file is
    ever written where `tempfile` would have looked."""
    snapshot = Path(tempfile.mkdtemp(prefix="workflow-release-", dir=dir))
    try:
        os.chmod(snapshot, 0o700)
        shutil.copyfile(tree / MANIFEST_NAME, snapshot / MANIFEST_NAME)
        manifest = json.loads((snapshot / MANIFEST_NAME).read_text())
        for record in manifest["artifacts"] + manifest["templates"]:
            location = record["location"]
            if not isinstance(location, str):
                raise ReleaseIntegrityError(
                    f"manifest.json at {tree} is malformed: a location that is not text "
                    f"({location!r})", kind="manifest-shape")
            parts = location.split("/")
            if location.startswith("/") or any(p in ("", ".", "..") for p in parts):
                raise ReleaseIntegrityError(f"unsafe manifest location {location!r}",
                                            kind="local-release")
            source = tree / location
            if source.is_symlink():
                raise ReleaseIntegrityError(f"{location} is a link", kind="local-release")
            dest = snapshot / location
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            os.chmod(dest, 0o755 if record.get("executable") else 0o644)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        shutil.rmtree(snapshot, ignore_errors=True)
        raise ReleaseIntegrityError(f"cannot snapshot the release at {tree}: {exc}",
                                    kind="local-release") from exc
    except BaseException:
        shutil.rmtree(snapshot, ignore_errors=True)
        raise
    return snapshot


def _snapshot_problems(snapshot: Path, version: str, manifest_sha256: str | None) -> list[str]:
    """Why `snapshot` is not release `version` bound to `manifest_sha256`
    (`None`: bound to its own manifest only). Empty means it is."""
    actual = file_sha256(snapshot / MANIFEST_NAME)
    if manifest_sha256 is not None and actual != manifest_sha256:
        return [f"manifest.json has digest {actual}, the pin records {manifest_sha256}"]
    try:
        release = Release(snapshot)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"unreadable manifest: {exc}"]
    if release.version != version:
        return [f"manifest names release {release.version!r}, not {version!r}"]
    return release.verify()


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def cache_root(option: str | None = None, environ=None) -> Path:
    """`--release-cache`, else the environment, else the XDG cache directory."""
    environ = os.environ if environ is None else environ
    if option:
        return Path(option)
    if environ.get(CACHE_ENV):
        return Path(environ[CACHE_ENV])
    if environ.get("XDG_CACHE_HOME"):
        return Path(environ["XDG_CACHE_HOME"]) / "workflow-manager" / "releases"
    return Path.home() / ".cache" / "workflow-manager" / "releases"


class ReleaseCache:
    """Verified, extracted packages under `<root>/<version>/`: the three
    assets, `tree/` and `complete` (the archive digest, written last)."""

    #: Test seam: called with (snapshot, entry) between the snapshot copy and
    #: the snapshot check, to stand in for a writer that ignores the lock.
    _after_snapshot_copy: Callable[[Path, Path], None] | None = None

    def __init__(self, root: Path, source: ReleaseSource | None, pins: Pins, *,
                 discover: bool = False, admit: Callable[[Release], object] | None = None):
        self.root = Path(root)
        self.source = source
        self.pins = pins
        #: Whether a version with no pin may be installed (3.3); `--pinned-only` is False.
        self.discover = discover
        #: Called with the fetched release, still in private staging, before it
        #: is promoted into the cache: an error it raises leaves the cache as it
        #: was (the command's own refusals, such as `min_manager_version`).
        self.admit = admit

    def entry(self, version: str) -> Path:
        return self.root / version

    def identity(self) -> str | None:
        """Which source this run names (`github:<repository>`, `dir:`, `template:`)."""
        return self.source.identity(self.pins.repository) if self.source is not None else None

    def cached(self, version: str) -> bool:
        """Whether the entry holds the package (no network, no lock)."""
        pin = self.pins.get(version)
        if pin is not None:
            return self._is_hit(self.entry(version), pin, TRUST_PINNED)
        if not is_strict_version(version):
            raise not_a_version(version)
        if not self.discover:
            raise self._unpinned(version)
        local = self._local_pin(version)
        return local is not None and self._is_hit(self.entry(version), local, TRUST_DISCOVERED)

    def cached_manifest(self, version: str) -> bytes | None:
        """The manifest of a cache entry this run trusts (a hit for its pin or
        for this source), or None. No network, no lock."""
        try:
            pin = self.pins.get(version)
            trust = TRUST_PINNED
            if pin is None:
                if not self.discover or not is_strict_version(version):
                    return None
                pin, trust = self._local_pin(version), TRUST_DISCOVERED
            if pin is None or not self._is_hit(self.entry(version), pin, trust):
                return None
            data = (self.entry(version) / TREE_NAME / MANIFEST_NAME).read_bytes()
            # The bytes just read are the ones the pin names: a concurrent
            # replacement of the entry after the hit check is not served.
            return data if hashlib.sha256(data).hexdigest() == pin.manifest_sha256 else None
        except (ReleaseNotPublishedError, ReleaseIntegrityError, OSError):
            return None

    def _unpinned(self, version: str) -> ReleaseNotPublishedError:
        return ReleaseNotPublishedError(
            f"release {version} is not published: this Manager has no pin for it "
            f"(pinned: {', '.join(self.pins.versions()) or 'none'})", kind="unpinned")

    def _stored_source(self, entry: Path) -> dict | None:
        """The entry's `SOURCE` record, or None when it has none or it is unreadable."""
        try:
            data = json.loads((entry / SOURCE_NAME).read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _source_matches(self, entry: Path) -> bool:
        stored = self._stored_source(entry)
        return (stored is not None and stored.get("trust") == TRUST_DISCOVERED
                and self.identity() is not None and stored.get("from") == self.identity())

    def _local_pin(self, version: str) -> Pin | None:
        """The derived pin of a discovered entry that this run's source wrote:
        its own `SHA256SUMS` (a hit is still checked against it by `_is_hit`)."""
        entry = self.entry(version)
        try:
            if entry.is_symlink() or not (entry / COMPLETE_NAME).is_file() \
                    or not self._source_matches(entry):
                return None
            return derive_pin(version, (entry / SUMS_NAME).read_text("utf-8", "replace"))
        except (OSError, ReleaseIntegrityError):
            return None

    def _derive(self, version: str) -> Pin:
        """The derived pin from the source's own `SHA256SUMS` (3.3)."""
        if self.source is None:
            raise self._unpinned(version)
        return derive_pin(version, self.source.read(version, SUMS_NAME, MAX_SUMS_BYTES)
                          .decode("utf-8", "replace"))

    def known_local(self) -> list[str]:
        """Versions usable with no network, oldest first: the pins, and cache
        entries that carry a `complete` marker and, when discovered, a `SOURCE`
        equal to this run's source (3.1)."""
        versions = set(self.pins.versions())
        if self.discover and self.root.is_dir():
            try:
                names = os.listdir(self.root)
            except OSError:
                names = []
            for name in names:
                if is_strict_version(name) and name not in versions \
                        and self._local_pin(name) is not None:
                    versions.add(name)
        return sorted(versions, key=_version_key)

    def _trust(self, version: str) -> tuple[Pin, str]:
        """The pin that binds `version`, and why it is trusted: `pinned` (the
        shipped pin) or `discovered` (derived from the source's `SHA256SUMS`,
        or from the entry this run's source already wrote)."""
        pin = self.pins.get(version)
        if pin is not None:
            return pin, TRUST_PINNED
        if not is_strict_version(version):
            raise not_a_version(version)
        if not self.discover:
            raise self._unpinned(version)
        return (self._local_pin(version) or self._derive(version)), TRUST_DISCOVERED

    def _record(self, pin: Pin, trust: str) -> dict:
        """The installation record's `source` for bytes bound this way."""
        if trust == TRUST_PINNED:
            return self.pins.source_record(pin.version)
        return {"kind": "package", "repository": self.pins.repository, "archive": pin.archive,
                "sha256": pin.sha256, "trust": TRUST_DISCOVERED, "from": self.identity()}

    @contextmanager
    def _locked(self, version: str, read_only: bool = False) -> Iterator[None]:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if read_only:
                # A lock leaf that is, or becomes, a link fails (ELOOP) instead
                # of redirecting the write.
                flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                handle = os.fdopen(os.open(self.root / f"{version}.lock", flags, 0o666), "a")
            else:
                handle = open(self.root / f"{version}.lock", "a")
        except OSError as exc:
            raise ReleaseUnavailableError(
                f"cannot use the release cache {self.root}: {exc} "
                f"(choose another with --release-cache or ${CACHE_ENV})",
                kind="cache-unusable") from exc
        with handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _is_hit(self, entry: Path, pin: Pin, trust: str = TRUST_PINNED, *,
                any_source: bool = False) -> bool:
        try:
            if trust == TRUST_DISCOVERED:
                if not (any_source or self._source_matches(entry)) or derive_pin(
                        pin.version, (entry / SUMS_NAME).read_text("utf-8", "replace")) != pin:
                    return False
            if (entry / COMPLETE_NAME).read_text().strip() != pin.sha256:
                return False
            if file_sha256(entry / pin.archive) != pin.sha256:
                return False
            tree = entry / TREE_NAME
            if file_sha256(tree / MANIFEST_NAME) != pin.manifest_sha256:
                return False
            release = Release(tree)
            return release.version == pin.version and not release.verify()
        except (OSError, ValueError, KeyError, TypeError, ReleaseIntegrityError):
            return False

    def _trusted_elsewhere(self, entry: Path, version: str) -> bool:
        """Whether `entry` is an intact discovered entry another source wrote:
        trusted for that source, so it is replaced only once its successor is
        admitted (`_fetch`), never discarded ahead of a refusal."""
        stored = self._stored_source(entry)
        if entry.is_symlink() or stored is None or stored.get("trust") != TRUST_DISCOVERED:
            return False
        try:
            own = derive_pin(version, (entry / SUMS_NAME).read_text("utf-8", "replace"))
        except (OSError, ReleaseIntegrityError):
            return False
        return self._is_hit(entry, own, TRUST_DISCOVERED, any_source=True)

    def _discard(self, entry: Path, why: str) -> None:
        if entry.exists() or entry.is_symlink():
            _log(f"discarding cache entry {entry}: {why}")
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError as exc:
                raise ReleaseUnavailableError(
                    f"cannot discard the cache entry {entry} ({why}): {exc}. Remove it "
                    f"by hand, or choose another cache with --release-cache or "
                    f"${CACHE_ENV}", kind="cache-unusable") from exc

    def _fetch(self, pin: Pin, trust: str = TRUST_PINNED, why: str | None = None) -> None:
        """Fetch, check and extract the package into a temporary sibling of
        the entry, admit it (`admit`), and only then discard the entry still
        there (for `why`) and rename the sibling into place. A refusal at any
        step leaves that entry as it was."""
        version = pin.version
        staging = Path(tempfile.mkdtemp(prefix=f".{version}.", dir=self.root))
        try:
            sums_path = staging / SUMS_NAME
            self.source.fetch(version, SUMS_NAME, sums_path)
            archive = staging / pin.archive
            self.source.fetch(version, pin.archive, archive)
            manifest_name = manifest_asset_name(version)
            manifest = staging / manifest_name
            self.source.fetch(version, manifest_name, manifest)

            sums = _parse_sums(sums_path)
            if trust == TRUST_DISCOVERED and set(sums) != {pin.archive, manifest_name}:
                raise ReleaseIntegrityError(
                    f"release {version}'s {SUMS_NAME} lists {sorted(sums)}, not exactly "
                    f"{pin.archive} and {manifest_name}", kind="digest")
            archive_digest = file_sha256(archive)
            if archive_digest != pin.sha256 or sums.get(pin.archive) != pin.sha256:
                raise ReleaseIntegrityError(
                    f"release {version}'s archive does not match its pin: downloaded "
                    f"{archive_digest}, {SUMS_NAME} lists {sums.get(pin.archive)}, "
                    f"the pin records {pin.sha256}", kind="digest")
            manifest_digest = file_sha256(manifest)
            if manifest_digest != pin.manifest_sha256 or \
                    sums.get(manifest_name) != pin.manifest_sha256:
                raise ReleaseIntegrityError(
                    f"release {version}'s manifest asset does not match its pin: downloaded "
                    f"{manifest_digest}, {SUMS_NAME} lists {sums.get(manifest_name)}, "
                    f"the pin records {pin.manifest_sha256}", kind="digest")

            extract_package(archive, staging / TREE_NAME, version)
            if file_sha256(staging / TREE_NAME / MANIFEST_NAME) != pin.manifest_sha256:
                raise ReleaseIntegrityError(
                    f"release {version}'s archive carries a manifest other than the pinned one",
                    kind="digest")
            if trust == TRUST_DISCOVERED:
                (staging / SOURCE_NAME).write_text(
                    json.dumps({"trust": TRUST_DISCOVERED, "from": self.identity()}) + "\n")
            (staging / COMPLETE_NAME).write_text(pin.sha256 + "\n")
            if self.admit is not None:
                self.admit(Release(staging / TREE_NAME))
            if why is not None:
                self._discard(self.entry(version), why)
            os.rename(staging, self.entry(version))
        except OSError as exc:
            raise ReleaseUnavailableError(
                f"cannot store release {version} in the cache {self.root}: {exc}",
                kind="cache-store") from exc
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _ensure_locked(self, pin: Pin, trust: str = TRUST_PINNED) -> Pin:
        """Make the entry hold the package; returns the pin that bound it (a
        discovered release is re-derived from the source on a refetch)."""
        entry = self.entry(pin.version)
        if self._is_hit(entry, pin, trust):
            return pin
        why = ("it does not match the pin" if trust == TRUST_PINNED
               else "it does not match its recorded checksums or source")
        if not self._trusted_elsewhere(entry, pin.version):
            self._discard(entry, why)     # a broken entry goes now, whatever follows
            why = None
        return self._refetch(pin, trust, why)

    def _refetch(self, pin: Pin, trust: str, why: str | None = None) -> Pin:
        if trust == TRUST_DISCOVERED:
            pin = self._derive(pin.version)
        self._fetch(pin, trust, why)
        return pin

    def ensure(self, version: str) -> Path:
        """Make the entry hold the package, fetching only on a miss. Returns
        the entry. Installs nothing, so it takes no snapshot."""
        pin, trust = self._trust(version)
        with self._locked(version):
            self._ensure_locked(pin, trust)
        return self.entry(version)

    def resolve(self, version: str, *, snapshot_parent: Path | None = None,
                read_only: bool = False) -> SnapshotRelease:
        """The pinned release, from a private snapshot verified under the lock.

        `snapshot_parent` and `read_only` are the read-only commands' (3.6):
        the validated parent of the snapshot, and the no-follow lock leaf.

        A snapshot that fails its check discards the entry and refetches once:
        `ReleaseUnavailableError` when that refetch cannot be made,
        `ReleaseIntegrityError` when its snapshot fails too.
        """
        pin, trust = self._trust(version)
        with self._locked(version, read_only):
            pin = self._ensure_locked(pin, trust)
            for attempt in (1, 2):
                entry = self.entry(version)
                try:
                    snapshot = _copy_snapshot(entry / TREE_NAME, snapshot_parent)
                except ReleaseIntegrityError as exc:
                    snapshot, problems = None, [str(exc)]
                else:
                    try:
                        if self._after_snapshot_copy is not None:
                            self._after_snapshot_copy(snapshot, entry)
                        problems = _snapshot_problems(snapshot, version, pin.manifest_sha256)
                    except BaseException:
                        shutil.rmtree(snapshot, ignore_errors=True)
                        raise
                    if not problems:
                        if trust == TRUST_DISCOVERED:
                            _log_once(f"using release {version}, discovered from "
                                      f"{self.identity()}: this Manager has no pin for it")
                        return SnapshotRelease(snapshot, self._record(pin, trust))
                    shutil.rmtree(snapshot, ignore_errors=True)
                if attempt == 2:
                    raise ReleaseIntegrityError(
                        f"release {version}'s cache entry changed while it was being copied, "
                        f"twice: {'; '.join(problems)}", kind="cache-changed")
                self._discard(entry, "it changed while it was being copied: "
                              + "; ".join(problems))
                pin = self._refetch(pin, trust)
        raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Choosing a release (`D-Discover`)
# ---------------------------------------------------------------------------


class Chooser:
    """The releases a command with no version given may mean, newest first.

    Candidates come from the pins, the cache entries this run's source wrote,
    `local` (the `--manager-root` alias) and, unless `--pinned-only`, the
    source's own listing. A listed release with no pin is *inspected* (its
    `SHA256SUMS` and manifest asset are read, in memory, and checked against
    each other) before it is offered. Nothing here raises on a network problem:
    a failed listing or a failed candidate is one stderr line and the walk goes
    on, ending at the newest local release. The installed release is a
    `floor`: nothing older is offered, and `cut_by_floor` says the walk stopped
    for it (3.2).

    The generator is lazy, so a caller that takes the first usable candidate
    reads no more than that candidate's metadata."""

    def __init__(self, cache: ReleaseCache, *, local=(), floor: str | None = None):
        self.cache = cache
        self.local = set(local)
        self.floor = floor
        self.cut_by_floor = False
        #: Why discovery found nothing (offline, deadline), or None.
        self.offline: str | None = None
        #: Versions whose metadata could be read but which were skipped, with why.
        self.skipped: dict[str, str] = {}
        self.deadline = Deadline()

    def _newest_usable(self, known: list[str]) -> str:
        usable = [v for v in known if self.floor is None
                  or _version_key(v) >= _version_key(self.floor)]
        return usable[-1] if usable else "no release known locally"

    def _go_offline(self, reason: str, known: list[str]) -> None:
        self.offline = reason
        _log(f"could not look for newer releases: {reason}; using {self._newest_usable(known)}")

    def candidates(self) -> Iterator[str]:
        known = sorted(set(self.cache.known_local()) | self.local, key=_version_key)
        listed: tuple[str, ...] = ()
        if self.cache.discover and self.cache.source is not None:
            try:
                listing = self.cache.source.listing(self.cache.pins.repository, self.deadline)
            except (DiscoveryFailure, ReleaseUnavailableError, OSError) as exc:
                self._go_offline(getattr(exc, "reason", None) or str(exc), known)
            else:
                if listing is not None:
                    listed = listing.versions
                    for version, why in listing.rejected.items():
                        self.skipped[version] = why
                        _log(f"skipping release {version}: {why}")
        for version in sorted(set(known) | set(listed), key=_version_key, reverse=True):
            if self.floor is not None and _version_key(version) < _version_key(self.floor):
                self.cut_by_floor = True
                return
            if version in known:
                yield version
                continue
            if self.offline is not None:
                continue
            try:
                self.cache.source.inspect(version, self.deadline)
            except DiscoveryFailure as exc:
                if exc.expired:
                    self._go_offline(exc.reason, known)
                else:
                    self._skip(version, exc.reason)
                continue
            except (ReleaseUnavailableError, ReleaseIntegrityError, OSError, ValueError) as exc:
                self._skip(version, str(exc))
                continue
            yield version

    def _skip(self, version: str, reason: str) -> None:
        self.skipped[version] = reason
        _log(f"could not use release {version}: {reason}; skipping it")


# ---------------------------------------------------------------------------
# Local directories
# ---------------------------------------------------------------------------


def local_release(directory: Path, requested_version: str | None, pins: Pins,
                  snapshot_parent: Path | None = None) -> SnapshotRelease:
    """An unpackaged release directory, under the pin rule (INV-2).

    Its own manifest's version `V` must equal `requested_version` when one is
    given. A pinned `V` must match its pin's `manifest_sha256`, and is then
    recorded as the package it is a copy of; an unpinned `V` is an unpublished
    release, checked against its own manifest and recorded as local. Either
    way it is used through a verified private snapshot.
    """
    directory = Path(directory)
    try:
        version = Release(directory).version
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReleaseIntegrityError(f"{directory} is not a release: {exc}",
                                    kind="local-release") from exc
    if version is None:
        raise ReleaseIntegrityError(
            f"manifest.json at {directory} is malformed: workflow_version is null, not text",
            kind="manifest-shape")
    if requested_version is not None and version != requested_version:
        raise ReleaseIntegrityError(
            f"{directory} holds release {version}, not the requested {requested_version}",
            kind="local-release")
    try:
        hash(version)
    except TypeError:
        raise ReleaseIntegrityError(
            f"manifest.json at {directory} is malformed: workflow_version is a "
            f"{type(version).__name__}, not text", kind="manifest-shape") from None
    pin = pins.get(version)
    if pin is not None:
        actual = file_sha256(directory / MANIFEST_NAME)
        if actual != pin.manifest_sha256:
            raise ReleaseIntegrityError(
                f"{directory} claims published release {version}, but its manifest.json "
                f"has digest {actual} and the pin records {pin.manifest_sha256}",
                kind="local-release")
        source = pins.source_record(version)
    else:
        source = {"kind": "local"}
    snapshot = _copy_snapshot(directory, snapshot_parent)
    problems = _snapshot_problems(snapshot, version, pin.manifest_sha256 if pin else None)
    if problems:
        shutil.rmtree(snapshot, ignore_errors=True)
        raise ReleaseIntegrityError(
            f"release {version} at {directory} fails verification: " + "; ".join(problems),
            kind="local-release")
    if pin is not None:
        _log(f"using a local copy of published release {version} from {directory}")
    return SnapshotRelease(snapshot, source)
