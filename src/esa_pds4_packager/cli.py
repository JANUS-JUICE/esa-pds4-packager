"""``esa-pds4-packager`` command: show or update the installed pds4-packager.

    esa-pds4-packager status
    esa-pds4-packager update [--force]

Settings come from the usual `Config` sources (``ESA_PDS4_PACKAGER_*``
environment variables, e.g. ``ESA_PDS4_PACKAGER_VERSION=2.10``), so worker
images can run ``esa-pds4-packager update`` at build or start.
"""

from __future__ import annotations

import argparse
import json
import sys

from esa_pds4_packager import log_enable
from esa_pds4_packager.config import default_settings
from esa_pds4_packager.packager import PDS4Packager


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="esa-pds4-packager", description=__doc__.split("\n")[0],
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Show the installed packager and configuration.")
    update = commands.add_parser(
        "update",
        help="Install, or update to the newest build for the configured version, "
        "and sync the mission configuration if it changed.",
    )
    update.add_argument(
        "--force",
        action="store_true",
        help="Re-sync the configuration even if unchanged.",
    )
    args = parser.parse_args(argv)

    log_enable(level="INFO")
    packager = PDS4Packager(default_settings)
    if args.command == "update":
        try:
            packager.update(force=args.force)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    print(json.dumps(packager.status(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
