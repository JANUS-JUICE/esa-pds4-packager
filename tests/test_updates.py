"""ensure_installed's update checks, against a fake ESA server (no network)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
import requests

from esa_pds4_packager import updates
from esa_pds4_packager.config import Config
from esa_pds4_packager.packager import PDS4Packager
from esa_pds4_packager.updates import RELEASES_URL, SNAPSHOT_URL, Target

CLASSIFIERS = "https://example.test/juice/pds4-packager-classifiers.jar"
DICTIONARIES = "https://example.test/juice/snapshot/pds4-validate-data.jar"

LISTING = """<a href="pds4-packager-2.9.tar.gz">x</a>
<a href="pds4-packager-2.10.tar.gz">x</a>
<a href="pds4-packager-2.4.1.tar.gz">x</a>
<a href="pds4-packager-latest.tar.gz">x</a>"""


class FakeServer:
    """Stands in for requests.get/head; records every request and its timeout."""

    def __init__(self) -> None:
        self.online = True
        self.listing = LISTING
        self.etags: dict[str, str] = {
            CLASSIFIERS: "c1",
            DICTIONARIES: "d1",
            SNAPSHOT_URL: "s1",
        }
        self.requests: list[tuple[str, str, Any]] = []

    def _response(self, url: str, text: str = "", etag: str = "") -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = text.encode()  # noqa: SLF001
        if etag:
            response.headers["ETag"] = etag
        return response

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self.requests.append(("GET", url, kwargs.get("timeout")))
        if not self.online:
            raise requests.ConnectionError("offline")
        if url == RELEASES_URL:
            return self._response(url, self.listing)
        raise AssertionError(f"unexpected GET {url}")

    def head(self, url: str, **kwargs: Any) -> requests.Response:
        self.requests.append(("HEAD", url, kwargs.get("timeout")))
        if not self.online:
            raise requests.ConnectionError("offline")
        return self._response(url, etag=self.etags[url])


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    fake = FakeServer()
    monkeypatch.setattr(updates.requests, "get", fake.get)
    monkeypatch.setattr(updates.requests, "head", fake.head)
    return fake


def _fake_install(install: Path, version: str) -> None:
    """What a packager tarball unpacks to, minus the Java."""
    (install / "bin").mkdir(parents=True, exist_ok=True)
    for name in ("pds4-packager", "pds4-packager-config-synchronizer"):
        (install / "bin" / name).write_text("#!/bin/sh\n")
    (install / "lib").mkdir(exist_ok=True)
    for jar in (install / "lib").glob("pds4-packager-*.jar"):
        jar.unlink()
    (install / "lib" / f"pds4-packager-{version}.jar").write_text("")
    (install / "conf").mkdir(exist_ok=True)
    (install / "conf" / "synchronizer.properties").write_text(
        f"packager.juice.classifiers.url = {CLASSIFIERS}\n"
        "validate.juice.dictionaries.url = https://example.test/juice/pds4-validate-data.jar\n"
        f"validate.juice.dictionaries.snapshot.url = {DICTIONARIES}\n",
    )


class Recorder:
    def __init__(self, packager: PDS4Packager, monkeypatch: pytest.MonkeyPatch) -> None:
        self.downloads: list[Target] = []
        self.syncs = 0

        def download(
            self: PDS4Packager,
            force_download: bool = False,
            target: Target | None = None,
        ) -> None:
            assert target is not None
            recorder.downloads.append(target)
            _fake_install(self.install_path, target.version.replace("SNAPSHOT", "2.6"))

        def sync(self: PDS4Packager) -> None:
            recorder.syncs += 1
            self.etc_path.mkdir(parents=True, exist_ok=True)
            (self.etc_path / "pds4-validate-data.jar").write_bytes(b"jar")

        recorder = self
        monkeypatch.setattr(PDS4Packager, "download_and_setup_pds4_packager", download)
        monkeypatch.setattr(PDS4Packager, "sync", sync)


def _packager(tmp_path: Path, **options: Any) -> PDS4Packager:
    config = Config(
        mission="juice",
        workspace_location=tmp_path / "ws",
        temp_path=tmp_path / "tmp",
        log_engine="logging",
        **options,
    )
    return PDS4Packager(config)


def _installed(packager: PDS4Packager, version: str) -> None:
    """An existing installation with no update state (e.g. made by an older
    version of this wrapper), configuration already synced."""
    _fake_install(packager.install_path, version)
    packager.etc_path.mkdir(parents=True, exist_ok=True)
    (packager.etc_path / "pds4-validate-data.jar").write_bytes(b"old jar")


def test_latest_release_picks_the_highest_version_number(server: FakeServer) -> None:
    assert updates.latest_release(timeout=1) == "2.10"


def test_fresh_install_takes_the_latest_release_and_syncs(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path)
    recorder = Recorder(packager, monkeypatch)

    packager.ensure_installed()

    assert recorder.downloads == [Target("2.10", updates.release_url("2.10"))]
    assert recorder.syncs == 1
    assert packager.installed_version == "2.10"


def test_older_install_is_upgraded_to_latest(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path)
    _installed(packager, "2.6")
    recorder = Recorder(packager, monkeypatch)

    packager.ensure_installed()

    assert [t.version for t in recorder.downloads] == ["2.10"]
    assert recorder.syncs == 1


def test_up_to_date_install_makes_only_the_check_requests(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path, update_timeout_s=2.5)
    recorder = Recorder(packager, monkeypatch)
    packager.ensure_installed()
    server.requests.clear()

    packager.ensure_installed()

    assert recorder.downloads[1:] == []
    assert recorder.syncs == 1
    assert {(method, url) for method, url, _ in server.requests} == {
        ("GET", RELEASES_URL),
        ("HEAD", CLASSIFIERS),
        ("HEAD", DICTIONARIES),
    }
    assert {timeout for *_, timeout in server.requests} == {2.5}


def test_changed_configuration_on_the_server_is_synced(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path)
    recorder = Recorder(packager, monkeypatch)
    packager.ensure_installed()

    server.etags[DICTIONARIES] = "d2"
    packager.ensure_installed()

    assert len(recorder.downloads) == 1
    assert recorder.syncs == 2


def test_new_release_on_the_server_is_installed(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path)
    recorder = Recorder(packager, monkeypatch)
    packager.ensure_installed()

    server.listing += '\n<a href="pds4-packager-2.11.tar.gz">x</a>'
    packager.ensure_installed()

    assert [t.version for t in recorder.downloads] == ["2.10", "2.11"]
    assert recorder.syncs == 2


def test_pinned_version_is_kept_although_a_newer_release_exists(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path, version="2.6")
    _installed(packager, "2.6")
    recorder = Recorder(packager, monkeypatch)

    packager.ensure_installed()

    assert recorder.downloads == []
    assert ("GET", RELEASES_URL) not in {(m, u) for m, u, _ in server.requests}
    # The configuration is still kept current.
    assert recorder.syncs == 1


def test_pinned_version_different_from_the_installed_one_is_installed(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path, version="2.9")
    _installed(packager, "2.6")
    recorder = Recorder(packager, monkeypatch)

    packager.ensure_installed()

    assert recorder.downloads == [Target("2.9", updates.release_url("2.9"))]


def test_snapshot_is_reinstalled_when_the_server_build_changes(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path, version="SNAPSHOT")
    recorder = Recorder(packager, monkeypatch)
    packager.ensure_installed()
    packager.ensure_installed()
    assert len(recorder.downloads) == 1

    server.etags[SNAPSHOT_URL] = "s2"
    packager.ensure_installed()

    assert [t.version for t in recorder.downloads] == ["SNAPSHOT", "SNAPSHOT"]


def test_unreachable_server_keeps_the_installation_with_a_warning(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    packager = _packager(tmp_path)
    recorder = Recorder(packager, monkeypatch)
    packager.ensure_installed()

    server.online = False
    with caplog.at_level(logging.WARNING):
        packager.ensure_installed()  # must not raise

    assert len(recorder.downloads) == 1
    assert recorder.syncs == 1
    assert "keeping 2.10" in caplog.text
    assert "keeping the one synced" in caplog.text


def test_check_updates_false_makes_no_request(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path, check_updates=False)
    _installed(packager, "2.6")
    recorder = Recorder(packager, monkeypatch)

    packager.ensure_installed()

    assert server.requests == []
    assert recorder.downloads == []
    assert recorder.syncs == 0


def test_check_updates_false_still_syncs_a_missing_configuration(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path, check_updates=False)
    _fake_install(packager.install_path, "2.6")
    recorder = Recorder(packager, monkeypatch)

    packager.ensure_installed()

    assert server.requests == []
    assert recorder.syncs == 1


def test_not_installed_and_offline_raises(tmp_path: Path, server: FakeServer) -> None:
    server.online = False
    packager = _packager(tmp_path)

    with pytest.raises(RuntimeError, match="not installed"):
        packager.ensure_installed()


def test_update_checks_even_with_check_updates_false(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path, check_updates=False)
    _installed(packager, "2.6")
    recorder = Recorder(packager, monkeypatch)

    packager.update()

    assert [t.version for t in recorder.downloads] == ["2.10"]


def test_synchronizer_urls_follow_the_snapshot_flag(tmp_path: Path) -> None:
    _fake_install(tmp_path, "2.10")

    assert updates.synchronizer_urls(tmp_path, "juice", snapshot=True) == [
        CLASSIFIERS,
        DICTIONARIES,
    ]
    assert updates.synchronizer_urls(tmp_path, "bepicolombo", snapshot=True) == []


def test_update_without_force_does_not_resync_an_unchanged_configuration(
    tmp_path: Path,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = _packager(tmp_path)
    recorder = Recorder(packager, monkeypatch)
    packager.ensure_installed()

    packager.update()
    assert recorder.syncs == 1

    packager.update(force=True)
    assert recorder.syncs == 2
