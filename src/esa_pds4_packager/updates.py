"""Discovering new pds4-packager versions and mission configurations on ESA's server.

Two things can be newer on the server than in an installation:

- the packager software (``bin/``, ``lib/``): the release tarballs under
  `RELEASES_URL` (the newest one is what ``version = "latest"`` means) or the
  rolling `SNAPSHOT_URL` build;
- the mission configuration jars under ``etc/`` (dictionaries, dictionary
  stacks, classifiers), which the packager's own config synchronizer
  downloads from the URLs in ``conf/synchronizer.properties``.

Every check is one small HTTP request with a short timeout
(`Config.update_timeout_s`). Any network failure raises `UpdateCheckError`,
which `PDS4Packager.ensure_installed` turns into a warning: offline, an
existing installation keeps working unchanged.

What was installed and synced is recorded in `STATE_FILE` next to the
installation, so a check only has to compare server metadata (ETag,
Last-Modified, size) with what was recorded.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests
from attrs import define

if TYPE_CHECKING:
    from collections.abc import Iterator

DOWNLOADS_URL = "https://planetary.esac.esa.int/pds4-packager/downloads"
RELEASES_URL = f"{DOWNLOADS_URL}/releases/"
SNAPSHOT_URL = f"{DOWNLOADS_URL}/snapshots/pds4-packager-SNAPSHOT.tar.gz"

LATEST = "latest"
SNAPSHOT = "SNAPSHOT"

STATE_FILE = "esa_pds4_packager_state.json"
"""Under `Config.workspace_location`, next to the ``pds4-packager/`` installation
(outside it, so a reinstall doesn't remove it)."""

LOCK_FILE = ".esa_pds4_packager.lock"

_RELEASE_RE = re.compile(r'href="pds4-packager-(\d+(?:\.\d+)*)\.tar\.gz"')
_LIB_JAR_RE = re.compile(r"^pds4-packager-(\d+(?:\.\d+)*(?:-SNAPSHOT)?)\.jar$")


class UpdateCheckError(RuntimeError):
    """The server could not be reached or answered unexpectedly."""


@define(frozen=True)
class Target:
    """The packager build a `Config.version` resolves to."""

    version: str
    """A release number (``"2.10"``) or ``"SNAPSHOT"``."""
    url: str


def version_key(version: str) -> tuple[int, ...]:
    """``"2.4.1"`` -> ``(2, 4, 1)``, for ordering release numbers."""
    return tuple(int(part) for part in version.split("."))


def release_url(version: str) -> str:
    return f"{RELEASES_URL}pds4-packager-{version}.tar.gz"


def _get(url: str, timeout: float) -> requests.Response:
    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise UpdateCheckError(f"{url}: {exc}") from exc
    return response


def latest_release(timeout: float) -> str:
    """The highest release number listed under `RELEASES_URL`."""
    listing = _get(RELEASES_URL, timeout).text
    versions = set(_RELEASE_RE.findall(listing))
    if not versions:
        raise UpdateCheckError(f"{RELEASES_URL}: no pds4-packager release listed")
    return max(versions, key=version_key)


def resolve_target(requested: str, timeout: float) -> Target:
    """The build ``requested`` (a `Config.version`) means right now.

    ``"latest"`` asks the server (raises `UpdateCheckError` offline);
    ``"SNAPSHOT"`` and an explicit release number need no request.
    """
    if requested.lower() == LATEST:
        version = latest_release(timeout)
        return Target(version, release_url(version))
    if requested.upper() == SNAPSHOT:
        return Target(SNAPSHOT, SNAPSHOT_URL)
    return Target(requested, release_url(requested))


def fingerprint(url: str, timeout: float) -> str:
    """ETag, Last-Modified and size of ``url`` from a HEAD request: changes
    whenever the file on the server does."""
    try:
        response = requests.head(url, timeout=timeout, allow_redirects=True)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise UpdateCheckError(f"{url}: {exc}") from exc
    headers = response.headers
    parts = [
        headers.get("ETag", ""),
        headers.get("Last-Modified", ""),
        headers.get("Content-Length", ""),
    ]
    if not any(parts):
        raise UpdateCheckError(f"{url}: no ETag, Last-Modified or Content-Length")
    return "|".join(parts)


def installed_lib_version(install_dir: Path) -> str | None:
    """The version of the packager installed in ``install_dir``, read from
    its ``lib/pds4-packager-<version>.jar`` (``None`` if not installed)."""
    lib = install_dir / "lib"
    if not lib.is_dir():
        return None
    for jar in lib.iterdir():
        match = _LIB_JAR_RE.match(jar.name)
        if match:
            return match.group(1)
    return None


def synchronizer_urls(install_dir: Path, mission: str, *, snapshot: bool) -> list[str]:
    """The URLs the config synchronizer downloads for ``mission`` (its
    classifiers and dictionaries jars), from ``conf/synchronizer.properties``.

    The synchronizer's mission keys can be abbreviations (BepiColombo is
    ``bc``), so a mission whose name has no ``<prefix>.<mission>.`` key gets
    no URL: its configuration is then synced only when ``etc/`` is missing.
    """
    properties = install_dir / "conf" / "synchronizer.properties"
    try:
        lines = properties.read_text(encoding="latin-1").splitlines()
    except OSError:
        return []
    values: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            values[key.strip()] = value.strip()
    dictionaries = f"validate.{mission}.dictionaries"
    keys = [
        f"packager.{mission}.classifiers.url",
        f"{dictionaries}.snapshot.url" if snapshot else f"{dictionaries}.url",
    ]
    return [values[key] for key in keys if key in values]


def read_state(workspace: Path) -> dict[str, Any]:
    try:
        state = json.loads((workspace / STATE_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def write_state(workspace: Path, state: dict[str, Any]) -> None:
    path = workspace / STATE_FILE
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


@contextmanager
def update_lock(workspace: Path) -> Iterator[None]:
    """Serialize installs/syncs of one workspace across processes (POSIX
    ``flock``; no locking on Windows)."""
    workspace.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        yield
        return
    import fcntl

    with (workspace / LOCK_FILE).open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
