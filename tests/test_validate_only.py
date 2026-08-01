from pathlib import Path
from unittest.mock import MagicMock

import pytest

from esa_pds4_packager.config import Config
from esa_pds4_packager.packager import PDS4Packager, PDS4TechnicalError, ValidationResult


@pytest.fixture
def packager(tmp_path: Path) -> PDS4Packager:
    instance = PDS4Packager(config=Config())
    instance.bin_path.mkdir(parents=True, exist_ok=True)
    instance.validator_path.touch()
    return instance


def _archive(tmp_path: Path) -> Path:
    archive = tmp_path / "archive"
    archive.mkdir()
    return archive


def test_validator_path_points_at_the_standalone_executable(
    packager: PDS4Packager,
) -> None:
    assert packager.validator_path.name == "pds4-packager-validate"


def test_validate_runs_the_standalone_executable_not_the_packager(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`validate` must never invoke `packager_path` (which packages product
    into a delivery archive first) -- that's the whole point of it being
    the lighter-weight alternative."""
    run = MagicMock()
    run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)
    archive = _archive(tmp_path)

    packager.validate(archive)

    (command,), kwargs = run.call_args
    assert command[0] == str(packager.validator_path)
    assert "-i" in command
    assert str(archive) in command
    # No -o/output_dir concept at all -- pds4-packager-validate doesn't take one.
    assert "-o" not in command


def test_validate_passes_recursive_flag_by_default(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MagicMock()
    run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    packager.validate(_archive(tmp_path))

    (command,), _kwargs = run.call_args
    assert "-r" in command


def test_validate_omits_recursive_flag_when_disabled(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MagicMock()
    run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    packager.validate(_archive(tmp_path), recursive=False)

    (command,), _kwargs = run.call_args
    assert "-r" not in command


def test_validate_returns_a_normal_result(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MagicMock()
    run.return_value = MagicMock(returncode=1, stdout="not valid", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    result = packager.validate(_archive(tmp_path))

    assert result == ValidationResult(is_valid=False, stdout="not valid", stderr="")


def test_validate_raises_pds4_technical_error_on_a_crash(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MagicMock()
    run.return_value = MagicMock(
        returncode=1,
        stdout="",
        stderr="java.lang.NullPointerException: json is null",
    )
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    with pytest.raises(PDS4TechnicalError):
        packager.validate(_archive(tmp_path))


def test_validate_passes_java_home_env_to_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    java_home = tmp_path / "jdk"
    packager = PDS4Packager(config=Config(java_home=java_home))
    packager.bin_path.mkdir(parents=True, exist_ok=True)
    packager.validator_path.touch()

    run = MagicMock()
    run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    packager.validate(_archive(tmp_path))

    _, kwargs = run.call_args
    assert kwargs["env"]["JAVA_HOME"] == str(java_home)


def test_validate_raises_if_the_validator_executable_is_missing(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    packager = PDS4Packager(config=Config(workspace_location=workspace))
    packager.bin_path.mkdir(parents=True, exist_ok=True)
    packager.synchronizer_path.touch()
    # validator_path deliberately left missing.

    with pytest.raises(FileNotFoundError):
        packager.validate(_archive(tmp_path))
