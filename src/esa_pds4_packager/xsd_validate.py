"""Fast, in-process PDS4 XML Schema (XSD) validation -- no JVM subprocess at
all, unlike `packager.PDS4Packager.validate`/`validate_archive`, both of
which shell out to a Java tool that pays real, fixed JVM-startup cost on
every single call.

Only checks what XSD structural/type validation covers: does every element
conform to its declared type and constraints (`minInclusive`, enumerations,
required children, ...)? It does *not* run Schematron rules (cross-field/
conditional business constraints some PDS4 dictionaries also carry), does
not check that a product's referenced data file actually matches what its
label describes, and does not check PSA context-product/dictionary-stack
registration -- see `packager.PDS4Packager.validate`'s own docstring for
those. In practice, most real-world PDS4 label defects (a value violating a
declared facet, a malformed number, a missing required element) are exactly
what XSD validation catches, at a small fraction of the cost -- see
`PDS4Packager.validate_xsd`.

The XSDs themselves come from ``pds4-validate-data.jar``, bundled with the
downloaded packager stack (``etc/pds4-validate-data.jar`` under its
``workspace_location`` -- see `PDS4Packager.etc_path`) -- the exact same
dictionary set `validate`/`validate_archive` use, extracted once into a
flat local cache directory (`PDS4Packager.dictionaries_cache_path`) keyed
by filename: every PDS4 dictionary XSD in a given stack has a globally
unique basename, and a label's own ``xsi:schemaLocation`` URLs (e.g.
``https://pds.nasa.gov/pds4/pds/v1/PDS4_PDS_1J00.xsd``) always resolve to
one by basename -- confirmed against the JUICE stack this was built
against; if some other stack ever violates that assumption, resolution
would just fail closed (a missing/unresolved import), not silently
validate against the wrong schema.
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

from lxml import etree

if TYPE_CHECKING:
    from collections.abc import Iterable

_XSI_SCHEMA_LOCATION = "{http://www.w3.org/2001/XMLSchema-instance}schemaLocation"

_SUMMARY_LOG_PREFIX = "esa_pds4_packager.xsd_validate"
"""Prefix for `validate_directory`'s own info/summary lines (how many
products found, overall pass/fail) -- e.g. ``[INFO ] esa_pds4_packager.xsd_validate:
Validating 67 PDS4 products found in ...``. Deliberately distinct from
`_FINDING_MARKER`: a summary line is never a per-product finding, and a
caller scraping for findings by marker must not pick up "N products raised
validation issues" as if it were one."""

_FINDING_MARKER = "XsdValidator:"
"""Marker every per-product finding line (a schema violation, a malformed
document, a label missing ``xsi:schemaLocation``) carries, e.g. ``[ERROR]
XsdValidator: a.lblx - line 190: ...`` -- mirrors ``[ERROR]
e.p.v.Pds4ValidatorImpl: a.lblx - ...``'s shape (so existing
marker-based log-scraping/summarizing code can recognize this validator's
findings too, by adding this marker alongside NASA's own) without
claiming to *be* NASA's own validator, which this deliberately isn't."""


class _LocalResolver(etree.Resolver):  # type: ignore[misc]
    """Resolves any XSD ``schemaLocation``/``xs:import`` URL to a local file
    in ``cache_dir`` by basename -- see the module docstring for why that's
    safe for this dictionary set. Returns ``None`` (falls through to
    lxml/libxml2's own default resolution, i.e. a real network fetch) for
    anything not found locally, rather than silently succeeding with
    nothing -- an unresolved import should fail loudly, not validate
    against an incomplete schema.
    """

    def __init__(self, cache_dir: Path) -> None:
        self._cache_dir = cache_dir

    def resolve(
        self, url: str, public_id: str | None, context: object,  # noqa: ARG002
    ) -> object:
        local = self._cache_dir / Path(url).name
        if local.is_file():
            return self.resolve_filename(str(local), context)
        return None


_CACHE_SOURCE = ".source"
"""File in the XSD cache recording which ``pds4-validate-data.jar`` (size and
mtime) it was extracted from."""


def extract_dictionaries(jar_path: Path, cache_dir: Path) -> None:
    """Extract every ``*.xsd`` in ``jar_path`` (``pds4-validate-data.jar``)
    into ``cache_dir``, flattened to just its basename. Cheap to call
    unconditionally: a no-op while ``cache_dir`` was extracted from this same
    jar (size and mtime, recorded in ``cache_dir/.source``); re-extracted
    from scratch once the jar changes, e.g. after a config sync -- see
    `PDS4Packager.ensure_xsd_cache`.
    """
    populated = cache_dir.is_dir() and any(cache_dir.glob("*.xsd"))
    try:
        stat = jar_path.stat()
    except OSError:
        if populated:  # no jar to compare with: keep what is there
            return
        raise
    source = f"{jar_path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
    marker = cache_dir / _CACHE_SOURCE
    if populated and marker.is_file() and marker.read_text() == source:
        return
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True)
    with zipfile.ZipFile(jar_path) as archive:
        for name in archive.namelist():
            if name.endswith(".xsd"):
                (cache_dir / Path(name).name).write_bytes(archive.read(name))
    marker.write_text(source)


def _build_schema(
    schema_location: str, cache_dir: Path, schema_cache: dict[str, etree.XMLSchema],
) -> etree.XMLSchema:
    """A combined `etree.XMLSchema` covering every namespace in ``schema_location``
    (a label root element's own ``xsi:schemaLocation`` attribute value: ``ns1
    url1 ns2 url2 ...``) -- built as a synthetic wrapper schema that
    `xs:import`\\ s each one, the standard way to validate a document against
    several namespaces' schemas at once. ``schema_cache``, keyed by the raw
    ``schema_location`` string, is the caller's to keep across calls: many
    labels in one directory typically declare an identical schema set, and
    building an `XMLSchema` isn't free.
    """
    if schema_location in schema_cache:
        return schema_cache[schema_location]

    tokens = schema_location.split()
    pairs = list(zip(tokens[0::2], tokens[1::2], strict=True))
    seen_namespaces: set[str] = set()
    imports = []
    for namespace, url in pairs:
        if namespace in seen_namespaces:
            continue
        seen_namespaces.add(namespace)
        imports.append(f'<xs:import namespace="{namespace}" schemaLocation="{url}"/>')
    wrapper_xml = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        + "".join(imports)
        + "</xs:schema>"
    )

    parser = etree.XMLParser()
    parser.resolvers.add(_LocalResolver(cache_dir))
    wrapper_doc = etree.fromstring(wrapper_xml.encode(), parser)
    schema = etree.XMLSchema(wrapper_doc)
    schema_cache[schema_location] = schema
    return schema


def _iter_label_files(directory: Path, *, recursive: bool) -> Iterable[Path]:
    patterns = ("*.xml", "*.lblx")
    walker = directory.rglob if recursive else directory.glob
    seen: set[Path] = set()
    for pattern in patterns:
        for path in sorted(walker(pattern)):
            if path not in seen:
                seen.add(path)
                yield path


def validate_directory(
    directory: Path, cache_dir: Path, *, recursive: bool = True,
) -> tuple[bool, str, str]:
    """Validate every ``*.xml``/``*.lblx`` label under ``directory`` against
    its own declared XSDs (resolved from ``cache_dir`` -- see
    `extract_dictionaries`). Returns ``(is_valid, stdout, stderr)``, the
    same shape `packager.PDS4Packager._run_and_classify` builds a
    `ValidationResult` from, so `PDS4Packager.validate_xsd` can share it.

    A label with no ``xsi:schemaLocation`` at all, or one that fails to
    parse as XML, counts as invalid (reported via `_FINDING_MARKER` lines,
    same as a schema violation) rather than being silently skipped.
    """
    files = list(_iter_label_files(directory, recursive=recursive))
    lines = [
        f"[INFO ] {_SUMMARY_LOG_PREFIX}: Validating {len(files)} PDS4 "
        f"products found in {directory}",
    ]
    schema_cache: dict[str, etree.XMLSchema] = {}
    is_valid = True

    for path in files:
        parser = etree.XMLParser()
        parser.resolvers.add(_LocalResolver(cache_dir))
        try:
            doc = etree.parse(str(path), parser)
        except etree.XMLSyntaxError as exc:
            is_valid = False
            lines.append(
                f"[ERROR] {_FINDING_MARKER} {path.name} - not well-formed "
                f"XML: {exc}",
            )
            continue

        schema_location = doc.getroot().get(_XSI_SCHEMA_LOCATION)
        if not schema_location:
            is_valid = False
            lines.append(
                f"[ERROR] {_FINDING_MARKER} {path.name} - no "
                "xsi:schemaLocation on the root element, cannot validate",
            )
            continue

        schema = _build_schema(schema_location, cache_dir, schema_cache)
        if schema.validate(doc):
            continue

        is_valid = False
        lines.extend(
            f"[ERROR] {_FINDING_MARKER} {path.name} - "
            f"line {error.line}: {error.message}"
            for error in schema.error_log
        )

    if is_valid:
        lines.append(
            f"[INFO ] {_SUMMARY_LOG_PREFIX}: PDS4 products in {directory} "
            "passed validation",
        )
    else:
        lines.append(
            f"[ERROR] {_SUMMARY_LOG_PREFIX}: PDS4 products in {directory} "
            "raised validation issues.",
        )

    return is_valid, "\n".join(lines), ""
