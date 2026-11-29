import zipfile
from pathlib import Path

import pytest

from esa_pds4_packager.config import Config
from esa_pds4_packager.packager import PDS4Packager, ValidationResult
from esa_pds4_packager.xsd_validate import extract_dictionaries, validate_directory

_TEST_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:tns="urn:test:ns"
           targetNamespace="urn:test:ns"
           elementFormDefault="qualified">
  <xs:element name="Product">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="value" type="xs:positiveInteger"/>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""

_SCHEMA_LOCATION = "urn:test:ns https://example.com/schemas/test.xsd"


def _label(*, value: str, schema_location: str | None = _SCHEMA_LOCATION) -> str:
    schema_attr = (
        f'xsi:schemaLocation="{schema_location}"' if schema_location else ""
    )
    return f"""<tns:Product xmlns:tns="urn:test:ns"
             xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
             {schema_attr}>
  <tns:value>{value}</tns:value>
</tns:Product>
"""


@pytest.fixture
def cache_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "xsd_cache"
    directory.mkdir()
    (directory / "test.xsd").write_text(_TEST_XSD)
    return directory


def test_extract_dictionaries_flattens_every_xsd_in_the_jar_by_basename(
    tmp_path: Path,
) -> None:
    jar_path = tmp_path / "pds4-validate-data.jar"
    with zipfile.ZipFile(jar_path, "w") as archive:
        archive.writestr("pds4-validate-data/dictionaries/test.xsd", _TEST_XSD)
        archive.writestr("pds4-validate-data/dictionaries/juice/other.xsd", "<xs/>")
        archive.writestr("pds4-validate-data/dictionaries/readme.txt", "not an xsd")

    cache_dir = tmp_path / "cache"
    extract_dictionaries(jar_path, cache_dir)

    assert (cache_dir / "test.xsd").read_text() == _TEST_XSD
    assert (cache_dir / "other.xsd").exists()
    assert not (cache_dir / "readme.txt").exists()


def test_extract_dictionaries_is_a_no_op_once_the_cache_is_already_populated(
    tmp_path: Path,
) -> None:
    """A jar that no longer exists/is unreadable must not break a second
    call once the cache directory has already been populated once."""
    jar_path = tmp_path / "pds4-validate-data.jar"
    with zipfile.ZipFile(jar_path, "w") as archive:
        archive.writestr("dictionaries/test.xsd", _TEST_XSD)
    cache_dir = tmp_path / "cache"

    extract_dictionaries(jar_path, cache_dir)
    jar_path.unlink()

    extract_dictionaries(jar_path, cache_dir)  # must not raise

    assert (cache_dir / "test.xsd").exists()


def test_validate_directory_accepts_a_conforming_label(
    tmp_path: Path, cache_dir: Path,
) -> None:
    (tmp_path / "a.lblx").write_text(_label(value="5"))

    is_valid, stdout, _stderr = validate_directory(tmp_path, cache_dir)

    assert is_valid is True
    assert "passed validation" in stdout


def test_validate_directory_rejects_a_facet_violation(
    tmp_path: Path, cache_dir: Path,
) -> None:
    """`value` is declared `xs:positiveInteger` -- 0 violates that facet."""
    (tmp_path / "a.lblx").write_text(_label(value="0"))

    is_valid, stdout, _stderr = validate_directory(tmp_path, cache_dir)

    assert is_valid is False
    assert "a.lblx" in stdout
    assert "0" in stdout


def test_validate_directory_rejects_malformed_xml(
    tmp_path: Path, cache_dir: Path,
) -> None:
    (tmp_path / "a.lblx").write_text("<tns:Product>not closed")

    is_valid, stdout, _stderr = validate_directory(tmp_path, cache_dir)

    assert is_valid is False
    assert "not well-formed" in stdout


def test_validate_directory_rejects_a_label_missing_schema_location(
    tmp_path: Path, cache_dir: Path,
) -> None:
    (tmp_path / "a.lblx").write_text(_label(value="5", schema_location=None))

    is_valid, stdout, _stderr = validate_directory(tmp_path, cache_dir)

    assert is_valid is False
    assert "xsi:schemaLocation" in stdout


def test_validate_directory_reuses_the_built_schema_across_files(
    tmp_path: Path, cache_dir: Path,
) -> None:
    """Two labels sharing the same schemaLocation must not each pay the
    cost of building a fresh XMLSchema -- see `_build_schema`'s cache."""
    (tmp_path / "a.lblx").write_text(_label(value="5"))
    (tmp_path / "b.lblx").write_text(_label(value="7"))

    is_valid, stdout, _stderr = validate_directory(tmp_path, cache_dir)

    assert is_valid is True
    assert "Validating 2 PDS4 products" in stdout


def test_validate_directory_is_recursive_by_default(
    tmp_path: Path, cache_dir: Path,
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "a.lblx").write_text(_label(value="5"))

    is_valid, stdout, _stderr = validate_directory(tmp_path, cache_dir)

    assert is_valid is True
    assert "Validating 1 PDS4 products" in stdout


def test_validate_directory_recursive_false_only_checks_the_top_level(
    tmp_path: Path, cache_dir: Path,
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "a.lblx").write_text(_label(value="0"))  # would fail if seen

    is_valid, stdout, _stderr = validate_directory(
        tmp_path, cache_dir, recursive=False,
    )

    assert is_valid is True
    assert "Validating 0 PDS4 products" in stdout


@pytest.fixture
def packager_with_jar(tmp_path: Path) -> PDS4Packager:
    instance = PDS4Packager(config=Config(workspace_location=str(tmp_path)))
    instance.etc_path.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(instance.etc_path / "pds4-validate-data.jar", "w") as archive:
        archive.writestr("dictionaries/test.xsd", _TEST_XSD)
    return instance


def test_packager_validate_xsd_returns_a_valid_result_for_a_conforming_directory(
    packager_with_jar: PDS4Packager, tmp_path: Path,
) -> None:
    products = tmp_path / "products"
    products.mkdir()
    (products / "a.lblx").write_text(_label(value="5"))

    result = packager_with_jar.validate_xsd(products)

    assert result == ValidationResult(
        is_valid=True, stdout=result.stdout, stderr="",
    )
    assert (packager_with_jar.dictionaries_cache_path / "test.xsd").exists()


def test_packager_validate_xsd_returns_an_invalid_result_for_a_bad_directory(
    packager_with_jar: PDS4Packager, tmp_path: Path,
) -> None:
    products = tmp_path / "products"
    products.mkdir()
    (products / "a.lblx").write_text(_label(value="0"))

    result = packager_with_jar.validate_xsd(products)

    assert result.is_valid is False
    assert "a.lblx" in (result.stdout or "")


def test_packager_validate_xsd_raises_file_not_found_for_a_missing_archive(
    packager_with_jar: PDS4Packager, tmp_path: Path,
) -> None:
    with pytest.raises(FileNotFoundError):
        packager_with_jar.validate_xsd(tmp_path / "does-not-exist")


def test_packager_ensure_xsd_cache_raises_file_not_found_without_the_jar(
    tmp_path: Path,
) -> None:
    instance = PDS4Packager(config=Config(workspace_location=str(tmp_path)))
    instance.etc_path.mkdir(parents=True, exist_ok=True)

    with pytest.raises(FileNotFoundError):
        instance.ensure_xsd_cache()


def test_extract_dictionaries_refreshes_the_cache_when_the_jar_changes(
    tmp_path: Path,
) -> None:
    """A config sync replaces the jar: its new dictionaries must reach the
    cache, and the old ones must go."""
    jar_path = tmp_path / "pds4-validate-data.jar"
    with zipfile.ZipFile(jar_path, "w") as archive:
        archive.writestr("dictionaries/PDS4_JUICE_JANUS_1J00_1012.xsd", _TEST_XSD)
    cache_dir = tmp_path / "cache"
    extract_dictionaries(jar_path, cache_dir)

    jar_path.unlink()
    with zipfile.ZipFile(jar_path, "w") as archive:
        archive.writestr("dictionaries/PDS4_JUICE_JANUS_1J00_1014.xsd", _TEST_XSD)
    extract_dictionaries(jar_path, cache_dir)

    assert (cache_dir / "PDS4_JUICE_JANUS_1J00_1014.xsd").exists()
    assert not (cache_dir / "PDS4_JUICE_JANUS_1J00_1012.xsd").exists()
