# Recent Changes

## 1.1.4 — 2026-12-11

Since 1.1.3:

Why upgrade:
- 0 additions, 0 fixes, 1 behavior changes.

Changed:
- Refresh Later, Earlier, Hash-Tags and Completions views after actions

Technical:
- 1 file changed, 4 insertions(+)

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
