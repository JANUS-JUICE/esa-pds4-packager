# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- `ensure_installed` keeps the installation current: with `check_updates`
  (default on) it asks ESA's server whether a newer packager build exists for
  `Config.version` and reinstalls it, and whether the mission configuration
  jars changed since the last sync and syncs them. Each check is one request
  with `update_timeout_s` (default 5 s); an unreachable server only logs a
  warning and the installation keeps working. `check_updates = False` makes no
  request at all. Updates are serialized across processes by a lock file.
- `Config.version = "latest"` (the new default): the highest release under
  `downloads/releases/` (2.10 today). `"SNAPSHOT"` is reinstalled when the
  snapshot tarball changes; a release number pins that release.
- `PDS4Packager.update(force=...)`, `.status()`, `.installed_version`,
  `.dictionary_stack`, and the `esa-pds4-packager status|update [--force]`
  command.

### Fixed

- `ensure_installed` never re-synced an existing installation (it tested a
  generator, always truthy, for `etc/*.xml`, while `etc/` holds jars).
- The `validate_xsd` cache was never refreshed after a sync; it is now
  re-extracted whenever `pds4-validate-data.jar` changes.
- A reinstall extracts to a staging directory and swaps it in with one rename;
  downloads have timeouts; `requests` is a declared dependency.
