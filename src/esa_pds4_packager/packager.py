import json
import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from datetime import datetime, timezone
from os import PathLike
from pathlib import Path
from tempfile import mkdtemp
from typing import Any

import requests
from attrs import define, field

from esa_pds4_packager import updates
from esa_pds4_packager.config import Config, default_settings
from esa_pds4_packager.updates import SNAPSHOT, Target, UpdateCheckError
from esa_pds4_packager.xsd_validate import extract_dictionaries, validate_directory

SYNC_TIMEOUT_S = 300
"""Upper bound for one run of the config synchronizer (it downloads a few MB)."""

DOWNLOAD_READ_TIMEOUT_S = 300
"""Read timeout for downloading a packager tarball (~80 MB); the connect
timeout is `Config.update_timeout_s`."""

_TECHNICAL_ERROR_MARKERS = ("PackagerErrorHandler: Technical error",)
"""Fixed substrings that always mean a tooling crash, not a PDS4
conformance finding. ``PackagerErrorHandler: Technical error`` is
pds4-packager's own internal crash handler
(`esa.pds4.packager.cli.PackagerErrorHandler`)."""

_TECHNICAL_ERROR_PATTERNS = (
    # Java's own "helpful NullPointerException" message (JEP 358, Java 14+)
    # -- e.g. NASA's `validate` launcher (gov.nasa.pds.validate.ValidateLauncher)
    # crashing with `Cannot invoke "JsonObject.get(String)" because "json" is
    # null` when a shared local reference-data cache is missing/corrupted.
    # Observed in practice under concurrent validation runs racing on the
    # same `/tmp` cache file.
    re.compile(r'Cannot invoke ".*?" because ".*?" is null'),
    re.compile(r"\bNullPointerException\b"),
)
"""Patterns that mean an uncaught Java exception crashed the validator
itself, as opposed to `esa.pds4.validate.Pds4ValidatorImpl`'s own
``[ERROR]`` lines (Xerces ``cvc-*`` messages), which report genuine
per-product PDS4 conformance findings and never match these. Neither
`_TECHNICAL_ERROR_MARKERS` nor these are meant to be an exhaustive,
hand-maintained list of every possible crash signature -- they're the
signatures actually observed crashing a real validation run; add to either
as new ones turn up."""


def _is_technical_error(text: str) -> bool:
    return any(marker in text for marker in _TECHNICAL_ERROR_MARKERS) or any(
        pattern.search(text) for pattern in _TECHNICAL_ERROR_PATTERNS
    )


@define
class ValidationResult:
    is_valid: bool
    stdout: str | None = field(default=None)
    stderr: str | None = field(default=None)

    def __bool__(self) -> bool:
        """
        Returns True if the validation is successful (is_valid is True).
        """
        return self.is_valid


class PDS4TechnicalError(RuntimeError):
    """
    Raised by `PDS4Packager.validate_archive` when pds4-packager itself
    crashed -- an environment/tooling failure (an incompatible JVM, a
    corrupted shared cache file, a Spring/Groovy bean-instantiation error)
    -- rather than completing and reporting on the archive's PDS4
    conformance. Detected from ``[ERROR] ...PackagerErrorHandler: Technical
    error`` in the captured output, as opposed to
    ``[ERROR] ...Pds4ValidatorImpl: ...`` lines, which are genuine
    per-product conformance findings and never raise this.

    Deliberately distinct from a `ValidationResult(is_valid=False, ...)`:
    collapsing both into "invalid" would misrepresent a broken toolchain as
    a real defect in the product being validated. Carries the full captured
    stdout/stderr for diagnostics.

    Only raised when the subprocess *also* exited non-zero: observed in
    practice under concurrent `validate`/`validate_archive` calls racing on
    a shared local reference-data cache file, the crash text above can show
    up in stderr *after* the tool has already reached and printed a real,
    successful conclusion (exit code 0) -- e.g. a non-fatal failure in some
    unrelated post-validation step. Gating on the exit code keeps that from
    discarding a perfectly good result.
    """

    def __init__(self, stdout: str, stderr: str) -> None:
        super().__init__(
            "pds4-packager crashed before completing validation (this is "
            "not a PDS4 conformance failure) -- see .stdout/.stderr for the "
            "underlying error. Common causes: an incompatible JVM "
            "(Config.java_home too old or too new for this packager build) "
            "or a corrupted shared cache file.",
        )
        self.stdout = stdout
        self.stderr = stderr


@define
class PDS4Packager:
    config: Config = field(factory=lambda: default_settings)

    @property
    def workspace_path(self) -> Path:
        """`Config.workspace_location`, which holds the installation and its
        update state (`updates.STATE_FILE`)."""
        return Path(self.config.workspace_location)

    @property
    def install_path(self) -> Path:
        """The ``pds4-packager/`` installation directory."""
        return self.workspace_path / "pds4-packager"

    @property
    def bin_path(self) -> Path:
        """
        Returns the path to the PDS4 packager bin directory.

        This is constructed based on the workspace location and mission.
        """
        return Path(self.config.workspace_location) / "pds4-packager" / "bin"

    @property
    def etc_path(self) -> Path:
        """
        Returns the path to the PDS4 packager etc directory.

        This is constructed based on the workspace location and mission.
        """
        return Path(self.config.workspace_location) / "pds4-packager" / "etc"

    @property
    def dictionaries_cache_path(self) -> Path:
        """
        Returns the directory `validate_xsd` extracts/caches PDS4 dictionary
        XSDs into (flat, keyed by filename) -- see `ensure_xsd_cache`.
        """
        return Path(self.config.workspace_location) / "pds4-packager" / "xsd_cache"

    @property
    def synchronizer_path(self) -> Path:
        """
        Returns the path to the PDS4 packager config synchronizer executable.

        This is constructed based on the workspace location and mission.
        """
        path = self.bin_path / "pds4-packager-config-synchronizer"
        if os.name == "nt":
            # On Windows, use the .bat extension for the synchronizer executable
            return path.with_suffix(".bat")
        return path

    @property
    def packager_path(self) -> Path:
        """
        Returns the path to the PDS4 packager executable.

        This is constructed based on the workspace location and mission.
        """
        path = self.bin_path / "pds4-packager"
        if os.name == "nt":
            # On Windows, use the .bat extension for the packager executable
            return path.with_suffix(".bat")
        return path

    @property
    def validator_path(self) -> Path:
        """
        Returns the path to the standalone, validate-only executable
        (``pds4-packager-validate``) -- NASA's `validate` tool run directly
        against a directory of PDS4 products, without pds4-packager's own
        packaging step first. Much lighter/faster than `packager_path` when
        only the pass/fail conformance result is needed -- see `validate`.
        """
        path = self.bin_path / "pds4-packager-validate"
        if os.name == "nt":
            return path.with_suffix(".bat")
        return path

    def _subprocess_env(self) -> dict[str, str] | None:
        """
        Environment for a pds4-packager subprocess call.

        Returns ``None`` (inherit the ambient environment unchanged) unless
        ``config.java_home`` is set, in which case ``JAVA_HOME`` is
        overridden and ``java_home/bin`` is prepended to ``PATH`` -- the
        packager's own launcher scripts prefer ``JAVA_HOME`` over whatever
        ``java`` is first on ``PATH`` (see e.g. its ``bin/pds4-packager``
        script), so setting both keeps this consistent regardless of how a
        given script resolves its Java executable.
        """
        if self.config.java_home is None:
            return None
        java_home = Path(self.config.java_home)
        env = dict(os.environ)
        env["JAVA_HOME"] = str(java_home)
        env["PATH"] = f"{java_home / 'bin'}{os.pathsep}{env.get('PATH', '')}"
        return env

    def sync(self) -> None:
        """
        Run the PDS4 packager config synchronizer.

        Args:
            workspace_path: Path to the workspace containing the extracted packager
        """
        self.config.logger.info(
            f"Running config synchronizer for mission: {self.config.mission}"
        )
        self.config.logger.debug(f"Config synchronizer path: {self.synchronizer_path}")

        try:
            result = subprocess.run(
                [str(self.synchronizer_path), "-m", self.config.mission, "-s"],
                check=False,
                capture_output=True,
                text=True,
                env=self._subprocess_env(),
                timeout=SYNC_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"Config synchronizer timed out after {SYNC_TIMEOUT_S} s",
            ) from exc

        if result.returncode != 0:
            self.config.logger.error(
                f"Config synchronizer failed with return code {result.returncode}",
            )
            self.config.logger.error(f"Stderr: {result.stderr}")
            self.config.logger.error(f"Stdout: {result.stdout}")
            raise RuntimeError(f"Config synchronizer failed: {result.stderr.strip()}")

        self.config.logger.info("Config synchronizer completed successfully")
        # The XSDs extracted for validate_xsd come from the jar just replaced.
        shutil.rmtree(self.dictionaries_cache_path, ignore_errors=True)
        if result.stdout:
            self.config.logger.debug(f"Config synchronizer output: {result.stdout}")
        if result.stderr:
            self.config.logger.warning(f"Config synchronizer stderr: {result.stderr}")

    def download_and_setup_pds4_packager(
        self,
        force_download: bool = False,
        target: Target | None = None,
    ) -> None:
        """
        Download the packager build ``target`` (default: what `Config.version`
        resolves to now, see `updates.resolve_target`) and install it into
        `install_path`, replacing any existing installation in one rename.

        Does nothing if a packager is already installed, unless
        ``force_download``. Does not sync the configuration: see `install`.
        """
        if self.synchronizer_path.exists() and not force_download:
            self.config.logger.info("PDS4 packager already set up, skipping download.")
            return
        if target is None:
            target = updates.resolve_target(
                self.config.version, self.config.update_timeout_s,
            )

        workspace_path = self.workspace_path.resolve()
        workspace_path.mkdir(parents=True, exist_ok=True)
        temp_path = Path(self.config.temp_path or workspace_path)
        temp_path.mkdir(parents=True, exist_ok=True)
        archive_file = temp_path / f"pds4-packager-{target.version}-{os.getpid()}.tar.gz"
        staging = workspace_path / f".pds4-packager.new-{os.getpid()}"
        retired = workspace_path / f".pds4-packager.old-{os.getpid()}"

        self.config.logger.info(
            f"Downloading PDS4 packager {target.version} from {target.url}",
        )
        try:
            response = requests.get(
                target.url,
                stream=True,
                timeout=(self.config.update_timeout_s, DOWNLOAD_READ_TIMEOUT_S),
            )
            response.raise_for_status()
            with open(archive_file, "wb") as f:
                f.writelines(response.iter_content(chunk_size=1 << 20))
            self.config.logger.debug(
                f"Downloaded {archive_file.stat().st_size} bytes to {archive_file}"
            )

            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir()
            self.config.logger.info(f"Extracting {archive_file} to {staging}")
            with tarfile.open(archive_file, "r:gz") as tar:
                if hasattr(tarfile, "data_filter"):
                    tar.extractall(staging, filter="data")
                else:  # Python < 3.12
                    tar.extractall(staging)  # noqa: S202
            extracted = staging / "pds4-packager"
            if not extracted.is_dir():
                raise RuntimeError(f"{target.url} has no pds4-packager/ directory")

            if self.install_path.exists():
                self.install_path.rename(retired)
            extracted.rename(self.install_path)
        finally:
            archive_file.unlink(missing_ok=True)
            shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(retired, ignore_errors=True)

    def install(self, force_download: bool = False, sync: bool = False) -> None:
        """
        Download and install the packager (`download_and_setup_pds4_packager`),
        then optionally run the config synchronizer.

        Takes the update lock (`updates.update_lock`), like `ensure_installed`.
        """
        self.config.logger.info("Installing PDS4 packager...")
        with updates.update_lock(self.workspace_path):
            state = updates.read_state(self.workspace_path)
            target = updates.resolve_target(
                self.config.version, self.config.update_timeout_s,
            )
            if force_download or not self.synchronizer_path.exists():
                self._install(target, state)
            if sync:
                self.config.logger.info("Running config synchronizer after installation.")
                self._sync_config(state, check=True, force=True)
            updates.write_state(self.workspace_path, state)
        self.config.logger.info("PDS4 packager installation complete.")

    def ensure_installed(self, *, force_update: bool = False) -> None:
        """
        Make sure the packager is installed, and up to date unless offline.

        - Not installed: install what `Config.version` resolves to and sync
          its configuration (needs the network).
        - Installed, and `Config.check_updates` (or ``force_update``): ask the
          server whether a newer packager build exists for `Config.version`
          (``"latest"``: the highest release; ``"SNAPSHOT"``: a changed
          snapshot tarball; a release number: only if a different one is
          installed) and reinstall it; then whether the mission configuration
          jars changed since the last sync, and sync them. Each check is one
          request with `Config.update_timeout_s`; if the server can't be
          reached the installation is kept as it is, with a warning.
        - ``check_updates = False``: no request at all; the configuration is
          synced only if ``etc/`` is missing.

        Serialized across processes sharing the workspace
        (`updates.update_lock`).
        """
        timeout = self.config.update_timeout_s
        check = self.config.check_updates or force_update
        with updates.update_lock(self.workspace_path):
            state = updates.read_state(self.workspace_path)
            if not self.packager_path.exists():
                self.config.logger.info("PDS4 packager not found, installing...")
                try:
                    target = updates.resolve_target(self.config.version, timeout)
                except UpdateCheckError as exc:
                    msg = (
                        f"PDS4 packager is not installed in {self.install_path} "
                        f"and the server can't be reached: {exc}"
                    )
                    raise RuntimeError(msg) from exc
                self._install(target, state)
                self._sync_config(state, check=True, force=True)
            elif check:
                try:
                    self._update_packager(state)
                except (UpdateCheckError, requests.RequestException, OSError) as exc:
                    self.config.logger.warning(
                        f"Could not check for a newer PDS4 packager ({exc}); "
                        f"keeping {self.installed_version}",
                    )

            if check or not self._config_jars_present():
                try:
                    self._sync_config(state, check=check)
                except (UpdateCheckError, RuntimeError) as exc:
                    if not self._config_jars_present():
                        raise
                    self.config.logger.warning(
                        f"Could not update the {self.config.mission} configuration "
                        f"({exc}); keeping the one synced "
                        f"{state.get('config_synced_at', 'earlier')}",
                    )
            updates.write_state(self.workspace_path, state)

        status = self.status()
        self.config.logger.info(
            f"PDS4 packager {status['version']} ready; {self.config.mission} "
            f"configuration from {status['config_date']}, default dictionary "
            f"stack {status['dictionary_stack']}",
        )

    def update(self, *, force: bool = False) -> None:
        """Check for and apply updates now, even with ``check_updates = False``.
        ``force`` also re-syncs the configuration when the server reports no
        change."""
        self.ensure_installed(force_update=True)
        if force:
            with updates.update_lock(self.workspace_path):
                state = updates.read_state(self.workspace_path)
                self._sync_config(state, check=True, force=True)
                updates.write_state(self.workspace_path, state)

    def _install(self, target: Target, state: dict[str, Any]) -> None:
        fingerprint = None
        if target.version == SNAPSHOT:
            try:
                fingerprint = updates.fingerprint(target.url, self.config.update_timeout_s)
            except UpdateCheckError as exc:
                self.config.logger.warning(f"No fingerprint for {target.url}: {exc}")
        self.download_and_setup_pds4_packager(force_download=True, target=target)
        state["packager"] = {
            "version": target.version,
            "url": target.url,
            "fingerprint": fingerprint,
        }
        # A fresh installation has no (or only bundled) configuration.
        state.pop("config", None)

    def _update_packager(self, state: dict[str, Any]) -> None:
        timeout = self.config.update_timeout_s
        target = updates.resolve_target(self.config.version, timeout)
        recorded = state.get("packager") or {}
        installed = recorded.get("version") or updates.installed_lib_version(
            self.install_path,
        )
        if target.version == SNAPSHOT:
            current = updates.fingerprint(target.url, timeout)
            if installed == SNAPSHOT and recorded.get("fingerprint") == current:
                return
            reason = "a new snapshot build is available"
        else:
            if installed == target.version:
                state.setdefault(
                    "packager",
                    {"version": target.version, "url": target.url, "fingerprint": None},
                )
                return
            reason = f"installed {installed}, wanted {target.version}"
        self.config.logger.info(f"Updating the PDS4 packager: {reason}")
        self._install(target, state)

    def _config_jars_present(self) -> bool:
        return (self.etc_path / "pds4-validate-data.jar").is_file()

    def _sync_config(
        self, state: dict[str, Any], *, check: bool, force: bool = False,
    ) -> None:
        """Run the synchronizer if ``force``, if ``etc/`` is missing, or (with
        ``check``) if the server's configuration jars differ from the ones
        last synced."""
        urls = updates.synchronizer_urls(
            self.install_path, self.config.mission, snapshot=True,
        )
        current = {
            url: updates.fingerprint(url, self.config.update_timeout_s) for url in urls
        } if check else {}
        if not force and self._config_jars_present() and (
            not current or current == state.get("config")
        ):
            return
        self.sync()
        if current:
            state["config"] = current
        state["config_synced_at"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds",
        )

    @property
    def installed_version(self) -> str | None:
        """The installed packager build: as recorded at install time
        (``"SNAPSHOT"`` or a release number), else read from its ``lib/``."""
        recorded = (updates.read_state(self.workspace_path).get("packager") or {}).get(
            "version",
        )
        return recorded or updates.installed_lib_version(self.install_path)

    @property
    def dictionary_stack(self) -> str | None:
        """The default PDS4 dictionary stack id of the synced configuration
        (``pds4-dictionary-stacks-applicability.json`` in
        ``etc/pds4-validate-data.jar``)."""
        jar = self.etc_path / "pds4-validate-data.jar"
        try:
            with zipfile.ZipFile(jar) as archive:
                name = next(
                    n for n in archive.namelist()
                    if n.endswith("pds4-dictionary-stacks-applicability.json")
                )
                value = json.loads(archive.read(name)).get("default")
        except (OSError, KeyError, StopIteration, ValueError, zipfile.BadZipFile):
            return None
        return str(value) if value is not None else None

    def status(self) -> dict[str, Any]:
        """What is installed: packager version, configuration date and
        default dictionary stack (for logs and the ``status`` command)."""
        jar = self.etc_path / "pds4-validate-data.jar"
        config_date = (
            datetime.fromtimestamp(jar.stat().st_mtime, timezone.utc).isoformat(
                timespec="seconds",
            )
            if jar.is_file()
            else None
        )
        return {
            "install_path": str(self.install_path),
            "version": self.installed_version,
            "requested_version": self.config.version,
            "config_date": config_date,
            "dictionary_stack": self.dictionary_stack,
        }

    def _clean_ansi(self, text: str) -> str:
        """
        Remove ANSI escape sequences from a string.

        Args:
            text: The input string potentially containing ANSI escape sequences.
        Returns:
            A cleaned string without ANSI escape sequences.
        """
        import re

        ansi_escape = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
        return ansi_escape.sub("", text)

    def validate_archive(
        self,
        archive: PathLike,
        output_dir: PathLike | None = None,
    ) -> ValidationResult:
        """
        Validate a PDS4 packager archive by extracting it and running the config synchronizer.

        Args:
            archive_file: Path to the PDS4 packager archive file
        """
        archive = Path(archive).resolve()

        if not self.synchronizer_path.exists():
            msg = f"PDS4 packager config synchronizer executable {self.synchronizer_path} does not exist. install the packager first."
            raise FileNotFoundError(msg)

        # ensure the output directory exists
        if output_dir is None:
            output_dir = Path(mkdtemp()).resolve()

        self.config.logger.info(f"Created temporary output directory: {output_dir}")

        packager = self.packager_path
        if not packager.exists():
            raise FileNotFoundError(
                f"PDS4 packager executable {packager} does not exist.",
            )

        if not archive.exists():
            raise FileNotFoundError(f"Archive file {archive} does not exist.")

        # Run the PDS4 packager command
        command = [str(packager), "-i", str(archive), "-o", str(output_dir), "-r"]
        return self._run_and_classify(command)

    def validate(
        self, archive: PathLike, *, recursive: bool = True,
    ) -> ValidationResult:
        """
        Validate a directory of PDS4 products directly (NASA's `validate`
        tool, via the standalone ``pds4-packager-validate`` executable),
        without packaging them into a delivery archive first.

        Much lighter/faster than `validate_archive`: no output directory is
        built at all, so this skips whatever `validate_archive`'s packaging
        step does beyond running the validator itself (assembling the AIP,
        writing every product into a fresh delivery-package layout, ...).
        Prefer this when only the pass/fail conformance result matters, not
        a built package -- use `validate_archive` (with a real
        ``output_dir``) when you actually want the packaged output kept.

        ``recursive`` (default ``True``) is ``pds4-packager-validate``'s own
        ``-r`` -- descend into subdirectories of ``archive`` looking for
        more PDS4 products, rather than only the ones directly inside it.
        """
        archive = Path(archive).resolve()

        if not self.synchronizer_path.exists():
            msg = f"PDS4 packager config synchronizer executable {self.synchronizer_path} does not exist. install the packager first."
            raise FileNotFoundError(msg)

        validator = self.validator_path
        if not validator.exists():
            raise FileNotFoundError(
                f"PDS4 packager validate executable {validator} does not exist.",
            )

        if not archive.exists():
            raise FileNotFoundError(f"Archive file {archive} does not exist.")

        command = [str(validator), "-i", str(archive)]
        if recursive:
            command.append("-r")
        return self._run_and_classify(command)

    def ensure_xsd_cache(self) -> None:
        """
        Populate `dictionaries_cache_path` from ``pds4-validate-data.jar``
        (bundled under `etc_path`) if it isn't already -- see
        `xsd_validate.extract_dictionaries`. Called automatically by
        `validate_xsd`; exposed separately so callers can pay this
        (small, one-time) cost up front instead of on the first
        `validate_xsd` call.
        """
        jar_path = self.etc_path / "pds4-validate-data.jar"
        if not jar_path.exists():
            raise FileNotFoundError(
                f"{jar_path} does not exist. install the packager first.",
            )
        extract_dictionaries(jar_path, self.dictionaries_cache_path)

    def validate_xsd(
        self, archive: PathLike, *, recursive: bool = True,
    ) -> ValidationResult:
        """
        Validate a directory of PDS4 products against their own declared
        XSDs only, in-process (no JVM subprocess) -- see the `xsd_validate`
        module docstring for exactly what this does and doesn't check, and
        why it's safe against this packager's dictionary set.

        By far the fastest of the three validation methods (no JVM
        startup, no Schematron): prefer it as the default, everyday check;
        fall back to `validate` (adds Schematron via NASA's `validate`
        tool) or `validate_archive` (also builds the delivery package) when
        their extra coverage is specifically needed.
        """
        archive = Path(archive).resolve()
        if not archive.exists():
            raise FileNotFoundError(f"Archive file {archive} does not exist.")

        self.ensure_xsd_cache()
        self.config.logger.info(f"Running XSD-only validation on: {archive}")
        is_valid, stdout, stderr = validate_directory(
            archive, self.dictionaries_cache_path, recursive=recursive,
        )
        if is_valid:
            self.config.logger.info("XSD validation completed successfully.")
        else:
            self.config.logger.error("XSD validation failed.")
        self.config.logger.debug(f"Stdout: {stdout}")
        return ValidationResult(is_valid, stdout=stdout, stderr=stderr)

    def _run_and_classify(self, command: list[str]) -> ValidationResult:
        """
        Run ``command`` (a `packager_path` or `validator_path` invocation),
        log its outcome, and either raise `PDS4TechnicalError` (a tooling
        crash -- see its docstring) or return a `ValidationResult`. Shared
        by `validate_archive` and `validate`: identical output handling,
        only the command itself (and what it produces on disk) differs.
        """
        self.config.logger.info(f"Running command: {' '.join(command)}")
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            env=self._subprocess_env(),
        )

        if result.returncode != 0:
            self.config.logger.error(
                f"Command failed with return code {result.returncode}"
            )
            self.config.logger.error(f"Stderr: {self._clean_ansi(result.stderr)}")
            self.config.logger.error(f"Stdout: {self._clean_ansi(result.stdout)}")

        else:
            self.config.logger.info("Command executed successfully.")
            self.config.logger.debug(f"Stdout: {self._clean_ansi(result.stdout)}")
            self.config.logger.debug(f"Stderr: {self._clean_ansi(result.stderr)}")

        stdout = self._clean_ansi(result.stdout)
        stderr = self._clean_ansi(result.stderr)
        if result.returncode != 0 and (
            _is_technical_error(stdout) or _is_technical_error(stderr)
        ):
            self.config.logger.error(
                "pds4-packager crashed (technical error, not a PDS4 "
                "conformance finding) -- see PDS4TechnicalError.stdout/.stderr",
            )
            raise PDS4TechnicalError(stdout, stderr)

        return ValidationResult(
            result.returncode == 0,
            stdout=stdout,
            stderr=stderr,
        )
