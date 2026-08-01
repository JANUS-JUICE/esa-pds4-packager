import os
import re
import subprocess
import tarfile
from os import PathLike
from pathlib import Path
from tempfile import mkdtemp

import requests
from attrs import define, field

from esa_pds4_packager.config import Config, default_settings
from esa_pds4_packager.xsd_validate import extract_dictionaries, validate_directory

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

        result = subprocess.run(
            [str(self.synchronizer_path), "-m", self.config.mission, "-s"],
            check=False,
            capture_output=True,
            text=True,
            env=self._subprocess_env(),
        )

        if result.returncode != 0:
            self.config.logger.error(
                f"Config synchronizer failed with return code {result.returncode}",
            )
            self.config.logger.error(f"Stderr: {result.stderr}")
            self.config.logger.error(f"Stdout: {result.stdout}")
            raise RuntimeError(f"Config synchronizer failed: {result.stderr.strip()}")

        self.config.logger.info("Config synchronizer completed successfully")
        if result.stdout:
            self.config.logger.debug(f"Config synchronizer output: {result.stdout}")
        if result.stderr:
            self.config.logger.warning(f"Config synchronizer stderr: {result.stderr}")

    def download_and_setup_pds4_packager(
        self,
        force_download: bool = False,
    ) -> None:
        """
        Download and setup PDS4 packager, then run the config synchronizer.

        Uses the instance attributes for configuration: workspace_location, version, mission, temp_path.

        Args:
            force_download: Whether to force download even if packager is already set up
        """

        # Use instance attributes directly
        workspace_location = self.config.workspace_location
        version = self.config.version
        temp_path = self.config.temp_path

        if not temp_path:
            import tempfile

            temp_path = Path(tempfile.gettempdir())

        archive_file = Path(temp_path) / f"pds4-packager-{version}.tar.gz"
        workspace_path = Path(workspace_location).resolve()

        if (
            workspace_path
            / "pds4-packager"
            / "bin"
            / "pds4-packager-config-synchronizer"
        ).exists():
            if not force_download:
                self.config.logger.info(
                    "PDS4 packager already set up, skipping download."
                )
                return
            self.config.logger.info("Force download enabled, proceeding with download.")

        if not workspace_path.exists():
            self.config.logger.debug(f"Creating workspace directory: {workspace_path}")
            workspace_path.mkdir(parents=True, exist_ok=True)

        # Remove existing archive if it exists
        if archive_file.exists():
            archive_file.unlink()

        # Determine download URL based on version
        if version == "SNAPSHOT":
            url = f"https://planetary.esac.esa.int/pds4-packager/downloads/snapshots/pds4-packager-{version}.tar.gz"
        else:
            url = f"https://planetary.esac.esa.int/pds4-packager/downloads/releases/pds4-packager-{version}.tar.gz"

        # Download the archive
        self.config.logger.info(f"Downloading PDS4 packager {version} from {url}")
        response = requests.get(url, stream=True)
        response.raise_for_status()

        with open(archive_file, "wb") as f:
            f.writelines(response.iter_content(chunk_size=8192))

        self.config.logger.debug(
            f"Downloaded {archive_file.stat().st_size} bytes to {archive_file}"
        )

        # Change to workspace directory
        original_cwd = os.getcwd()
        try:
            os.chdir(workspace_path)

            # Extract the archive
            self.config.logger.info(f"Extracting {archive_file} to {workspace_path}")
            with tarfile.open(archive_file, "r:gz") as tar:
                tar.extractall()

        finally:
            # Restore original working directory
            self.config.logger.debug(f"Restoring working directory to {original_cwd}")
            os.chdir(original_cwd)

    def install(self, force_download: bool = False, sync: bool = False) -> None:
        """
        Install the PDS4 packager by downloading and setting it up.

        This method is a wrapper around download_and_setup_pds4_packager with force_download set to True.
        """
        self.config.logger.info("Installing PDS4 packager...")
        self.download_and_setup_pds4_packager(force_download=force_download)
        self.config.logger.info("PDS4 packager installation complete.")
        if sync:
            self.config.logger.info("Running config synchronizer after installation.")
            self.sync()

    def ensure_installed(self) -> None:
        """
        Ensure the PDS4 packager is installed and set up.

        This method checks if the packager is already installed and runs the config synchronizer if needed.
        """
        self.config.logger.info("Ensuring PDS4 packager is installed...")
        if self.packager_path.exists():
            self.config.logger.info(
                f"PDS4 packager already exists at {self.packager_path}"
            )

        else:
            self.config.logger.info("PDS4 packager not found, installing...")
            self.install(force_download=True, sync=True)

        if not self.etc_path.glob("*.xml"):
            self.config.logger.warning(
                "No configuration files found in the etc directory. "
                "You may need to run the config synchronizer.",
            )
            self.sync()

        self.config.logger.info("PDS4 packager is ready for use.")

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
