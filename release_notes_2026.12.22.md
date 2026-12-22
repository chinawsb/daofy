# Daofy for Delphi v2026.12.22

## Added

- `structured_content` now supports adding child nodes and creating missing paths.
- `structured_content.set` rejects ambiguous multi-match updates unless `all=True` is explicit.
- Delphi automation can target a named popup menu with `MenuComponent|Caption`.

## Fixed

- `manage_component` PAS synchronization now uses the protected write path with locks, backups, authorization tracking, atomic replacement, and dirty-file marking.
- Generic structured-content writes are blocked for DFM, LFM, and FMX files where serialization could lose Delphi-specific structure.

## Tests

- `pytest -q`: 1647 passed, 85 skipped, 36 subtests passed.
