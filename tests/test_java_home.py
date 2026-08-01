import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from esa_pds4_packager.config import Config
from esa_pds4_packager.packager import PDS4Packager


def test_subprocess_env_is_none_when_java_home_unset() -> None:
    packager = PDS4Packager(config=Config(java_home=None))

    assert packager._subprocess_env() is None  # noqa: SLF001 -- testing the helper directly


def test_subprocess_env_overrides_java_home_and_prepends_path(
    tmp_path: Path,
) -> None:
    java_home = tmp_path / "jdk"
    packager = PDS4Packager(config=Config(java_home=java_home))

    env = packager._subprocess_env()  # noqa: SLF001 -- testing the helper directly

    assert env is not None
    assert env["JAVA_HOME"] == str(java_home)
    assert env["PATH"].startswith(str(java_home / "bin") + os.pathsep)
    # The rest of the ambient environment is preserved, not replaced.
    assert env["PATH"].endswith(os.environ.get("PATH", ""))


def test_sync_passes_java_home_env_to_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    java_home = tmp_path / "jdk"
    packager = PDS4Packager(config=Config(java_home=java_home))
    (packager.bin_path).mkdir(parents=True, exist_ok=True)

    run = MagicMock()
    run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    packager.sync()

    _, kwargs = run.call_args
    assert kwargs["env"]["JAVA_HOME"] == str(java_home)


def test_validate_archive_passes_java_home_env_to_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    java_home = tmp_path / "jdk"
    packager = PDS4Packager(config=Config(java_home=java_home))
    packager.bin_path.mkdir(parents=True, exist_ok=True)
    packager.packager_path.touch()
    archive = tmp_path / "archive"
    archive.mkdir()

    run = MagicMock()
    run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    packager.validate_archive(archive, output_dir=tmp_path / "out")

    _, kwargs = run.call_args
    assert kwargs["env"]["JAVA_HOME"] == str(java_home)
