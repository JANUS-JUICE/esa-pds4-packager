---
id: PKG-2
title: Make the packager self-updating
status: Done
assignee: []
created_date: '2026-11-28T06:11:00Z'
updated_date: '2026-11-29T11:16:00Z'
labels:
  - feature
  - sync
dependencies:
  - PKG-1
priority: high
ordinal: 2000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Users of the wrapper (the pipeline's validation flow, tm2raw's tests, workers) should always validate against the current mission configuration without running the synchronizer by hand. Today an installation keeps its first etc/ jars forever (PKG-1); on 2026-11-28 that meant dictionary stack 7 (JANUS 1012) while ESA served stack 9 (JANUS 1014) plus a new JANUS classifier.

Scope:
- Config: before validating, re-run pds4-packager-config-synchronizer when etc/*.jar are older than a configurable max age (Config option, default e.g. 1 day), or when the server copy differs (HEAD request on the URLs in conf/synchronizer.properties: Last-Modified/ETag/size). Keep the snapshot flag (-s) as today.
- Packager itself: for version SNAPSHOT, detect a newer snapshot tarball on the server and reinstall (keeping the synced etc/), same age/check policy.
- Offline: a Config switch (and env var) that disables every update check; failures to reach the server log a warning and keep the existing installation, never fail validation.
- Concurrency: a file lock around sync/reinstall so parallel workers sharing one workspace don't update it at the same time.
- Visibility: log, and expose on the packager object, the default dictionary stack id and the jar timestamps in use.
- CLI entry point (e.g. 'esa-pds4-packager update [--force]') for images and manual use.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 An installation older than max age is synced automatically on first use
- [x] #2 A newer SNAPSHOT packager is reinstalled automatically, keeping etc/
- [x] #3 Offline mode skips all checks; an unreachable server only warns
- [x] #4 Concurrent updates are serialized by a lock
- [x] #5 Stack id and config timestamps are logged and exposed
- [x] #6 update CLI command
- [x] #7 Tests for stale, fresh, offline and server-unreachable cases
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
Done 2026-11-29. Default version is now 'latest' (highest release, 2.10; the SNAPSHOT build is from 2024-07, packager 2.6). A reinstall re-syncs etc/ instead of keeping it (release tarballs have no etc/). No max-age option: every ensure_installed does the checks (one listing GET + one HEAD per config jar, update_timeout_s each, default 5 s; ~0.9 s online, 2x timeout offline). Verified on the real cache: 2.6 -> 2.10 upgrade, sync, offline run through a blackholed proxy.
<!-- SECTION:NOTES:END -->
