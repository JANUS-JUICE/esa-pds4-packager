---
id: PKG-1
title: ensure_installed never re-syncs an existing installation
status: Done
assignee: []
created_date: '2026-11-28T06:04:00Z'
updated_date: '2026-11-29T11:16:00Z'
labels:
  - bug
dependencies: []
priority: high
ordinal: 1000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
packager.py ensure_installed(): 'if not self.etc_path.glob("*.xml")' is always False (glob returns a generator, which is truthy), and etc/ holds .jar files, not .xml. So an installed packager is never synced and stays on its first dictionary stack (seen: stack 7 with JANUS 1012 while the server had stack 9 with 1014). Offer an explicit sync policy (e.g. ensure_installed(sync=True) or a max age for etc/*.jar) instead of the broken check.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 An existing installation can be synced through ensure_installed
- [x] #2 Test covering the existing-install path
<!-- AC:END -->
