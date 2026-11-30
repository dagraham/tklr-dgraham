# Recent Changes

## 1.1.3 — 2026-11-30

Since 1.1.2:

Why upgrade:
- 0 additions, 0 fixes, 2 behavior changes.

Changed:
- Close SQLite connections: CLI commands and backups
- Restore legacy priority names; commit derived tables after refresh

Internal:
- Update stale tests to current behaviour; suite fully green

Technical:
- 7 files changed, 157 insertions(+), 154 deletions(-)

Note: 1.1.3: Fixes legacy priority names in config.toml, “database is locked” when using the CLI while another tklr process is running, and connections left open by CLI commands and backups. The test suite is now fully green.

## 1.1.2 — 2026-11-27

Since 1.1.1:

Why upgrade:
- 0 additions, 0 fixes, 1 behavior changes.

Changed:
- Wrap long lines in details and help instead of truncating them

Technical:
- 1 file changed, 48 insertions(+), 11 deletions(-)

## 1.1.1 — 2026-11-27

Since 1.1.0:

Why upgrade:
- 0 additions, 0 fixes, 1 behavior changes.

Changed:
- Fit long list lines to the window with an ellipsis, keeping flags

Technical:
- 2 files changed, 63 insertions(+), 2 deletions(-)

Note: Fit long list lines to the window with an ellipsis, keeping flags
