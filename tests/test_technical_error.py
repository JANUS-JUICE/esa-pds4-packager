from pathlib import Path
from unittest.mock import MagicMock

import pytest

from esa_pds4_packager.config import Config
from esa_pds4_packager.packager import (
    PDS4Packager,
    PDS4TechnicalError,
    ValidationResult,
)


@pytest.fixture
def packager(tmp_path: Path) -> PDS4Packager:
    instance = PDS4Packager(config=Config())
    instance.bin_path.mkdir(parents=True, exist_ok=True)
    instance.packager_path.touch()
    return instance


def _archive(tmp_path: Path) -> Path:
    archive = tmp_path / "archive"
    archive.mkdir()
    return archive


def test_validate_archive_raises_pds4_technical_error_on_a_packager_crash(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash inside pds4-packager itself (e.g. an incompatible JVM) must
    not be reported as ValidationResult(is_valid=False, ...) -- that would
    misrepresent a broken toolchain as a real product defect."""
    run = MagicMock()
    run.return_value = MagicMock(
        returncode=1,
        stdout="[ERROR] e.p.p.c.PackagerErrorHandler: Technical error: \n"
        "BUG! ... Unsupported class file major version 70",
        stderr="",
    )
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    with pytest.raises(PDS4TechnicalError) as exc_info:
        packager.validate_archive(_archive(tmp_path), output_dir=tmp_path / "out")

    assert "Unsupported class file major version 70" in exc_info.value.stdout


def test_validate_archive_raises_pds4_technical_error_on_a_validator_npe(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NASA's `validate` launcher crashing with an uncaught
    NullPointerException (e.g. from a missing/corrupted shared reference-data
    cache file) is a tooling crash too, not a PDS4 conformance finding --
    even though it doesn't go through pds4-packager's own
    PackagerErrorHandler."""
    run = MagicMock()
    run.return_value = MagicMock(
        returncode=1,
        stdout="gov.nasa.pds.validate.ValidateLauncher - Cannot invoke "
        '"com.google.gson.JsonObject.get(String)" because "json" is null',
        stderr="",
    )
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    with pytest.raises(PDS4TechnicalError) as exc_info:
        packager.validate_archive(_archive(tmp_path), output_dir=tmp_path / "out")

    assert "json" in exc_info.value.stdout


def test_validate_archive_raises_pds4_technical_error_on_a_bare_npe(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MagicMock()
    run.return_value = MagicMock(
        returncode=1,
        stdout="",
        stderr="java.lang.NullPointerException: something was null",
    )
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    with pytest.raises(PDS4TechnicalError):
        packager.validate_archive(_archive(tmp_path), output_dir=tmp_path / "out")


def test_validate_archive_does_not_raise_when_the_process_still_exited_zero(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observed in practice: under concurrent validation runs racing on a
    shared local reference-data cache file, the validator can print a real,
    successful conclusion (`passed validation`) to stdout, exit 0, and
    *still* have a NullPointerException show up in stderr from some
    unrelated, non-fatal step. A crash-looking substring must not override
    an actual successful exit code -- that would discard a perfectly good
    result."""
    run = MagicMock()
    run.return_value = MagicMock(
        returncode=0,
        stdout="[INFO ] e.p.v.c.ValidationCli: PDS4 products in x passed validation",
        stderr='Cannot invoke "com.google.gson.JsonObject.get(String)" because '
        '"json" is null',
    )
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    result = packager.validate_archive(_archive(tmp_path), output_dir=tmp_path / "out")

    assert result.is_valid is True


def test_validate_archive_returns_a_normal_result_for_a_real_validation_failure(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuine PDS4 conformance finding (from the validator itself, not
    the packager's own crash handler) must still come back as a plain
    ValidationResult, not raise."""
    run = MagicMock()
    run.return_value = MagicMock(
        returncode=1,
        stdout="[ERROR] e.p.v.Pds4ValidatorImpl: a.lblx - cvc-type.3.1.3: "
        "The value '0' of element 'juice_janus:cover_logic_status' is not valid.",
        stderr="",
    )
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    result = packager.validate_archive(_archive(tmp_path), output_dir=tmp_path / "out")

    assert result == ValidationResult(
        is_valid=False,
        stdout=run.return_value.stdout,
        stderr="",
    )


def test_validate_archive_returns_a_normal_result_on_success(
    packager: PDS4Packager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MagicMock()
    run.return_value = MagicMock(returncode=0, stdout="all good", stderr="")
    monkeypatch.setattr("esa_pds4_packager.packager.subprocess.run", run)

    result = packager.validate_archive(_archive(tmp_path), output_dir=tmp_path / "out")

    assert result == ValidationResult(is_valid=True, stdout="all good", stderr="")
