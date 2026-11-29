from __future__ import annotations

import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import platformdirs
import typed_settings as ts
from attrs import field

if TYPE_CHECKING:
    from logging import Logger as StdLogger
    from typing import Literal

    from loguru._logger import Logger as LoguruLogger


def get_cache_dir() -> Path:
    """
    Get the directory for the PDS4 packager.
    """
    return Path(platformdirs.user_cache_dir("pds4-packager", "ESA"))


def get_tmp_dir() -> Path:
    return Path(tempfile.gettempdir())


@ts.settings
class Config:
    mission: str = ts.option(
        default="JUICE",
        help="Mission name",
        converter=str.lower,
    )
    version: str = ts.option(
        default="latest",
        help="pds4-packager build to use: 'latest' (the newest release on ESA's "
        "server, checked on every ensure_installed), 'SNAPSHOT' (the rolling "
        "snapshot build) or a release number such as '2.10' (pinned).",
        converter=str,
    )
    check_updates: bool = ts.option(
        default=True,
        help="Ask ESA's server for a newer packager build and mission "
        "configuration in ensure_installed. Unreachable server: warn and keep "
        "the installation. False: never make a request (offline use).",
    )
    update_timeout_s: float = ts.option(
        default=5.0,
        help="Timeout in seconds of each update-check request (and the connect "
        "timeout of a download).",
        converter=float,
    )
    workspace_location: Path = ts.option(factory=get_cache_dir)
    temp_path: Path = ts.option(factory=get_tmp_dir)
    log_engine: str = ts.option(
        default="loguru",
        help="Logging engine to use, either loguru or logging",
        converter=str.lower,
    )
    java_home: Path | None = ts.option(
        default=None,
        help="JAVA_HOME to use when running pds4-packager, overriding whatever "
        "'java' resolves to on the ambient PATH. The packager stack is a Java "
        "tool with real version constraints (e.g. a too-old JVM is missing "
        "methods it calls; a too-new one can break an older cached stack's "
        "bundled Groovy/ASM libraries) -- set this when the system default "
        "Java isn't a good match.",
    )

    _logger: Any = field(init=False, repr=False)

    @property
    def logger(self) -> LoguruLogger | StdLogger:
        """
        Get the logger type.
        """
        if not hasattr(self, "_logger"):
            self._logger = self._make_logger()

        return self._logger

    def _make_logger(self) -> LoguruLogger | StdLogger:
        if self.log_engine == "loguru":
            from loguru import logger as log

            return log
        if self.log_engine == "logging":
            import logging

            return logging.getLogger(__name__)
        raise ValueError(f"Unknown logger type: {self.logger}")


default_settings = ts.load(
    cls=Config,
    appname="esa_pds4_packager",
)
