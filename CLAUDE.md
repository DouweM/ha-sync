This is a CLI tool `ha-sync` that syncs Home Assistant UI configuration (dashboards, automations, helpers, etc.) to/from local YAML files.

It uses Python, Typer, Rich, Pydantic, and Logfire.
You should use uv, ruff, pyright, and pytest.

Key commands (all accept multiple paths, e.g., `automations/ scripts/`):
- `sync [PATHS...]`: Bidirectional sync using three-way diff (base/local/remote). Pulls remote changes, pushes local changes, detects conflicts. Supports `--theirs`/`--ours` for conflict resolution.
- `pull [PATHS...]`: Pull from HA. Uses three-way diff in git repos to preserve local changes in non-conflicting files (no stashing needed).
- `push [PATHS...]`: Push local changes to HA. Three-way: the base is what ha-sync last pushed/pulled (recorded in `.git/ha-sync/`, see `src/ha_sync/state.py`), else HEAD; changes made in HA since are listed, not reverted (`--ours` overrides). Pushes exactly what the preview lists. Always asks confirmation. Exit 1 on errors, 2 if not confirmed, 3 if something was held back.
- `diff [PATHS...]`: Show differences. Uses three-way diff in git repos (local changes / remote changes / conflicts).
- `validate [PATHS...] [-t]`: Validate YAML. Use `-t` to also validate templates against HA.
- `render <VIEW_PATH> [-u USER]`: Render a dashboard view as CLI text. Always pass `-u Douwe`. Use when asked to "show" or "render" a dashboard. If icons are missing or display incorrectly, fix the `ICON_EMOJI` mapping in `src/ha_sync/render.py` first - don't assume the dashboard YAML needs icon specifications.

Don't run `ha-sync` in the current directory, always use a temp dir if you want to test something. NEVER use destructive commands (e.g. `push`, `--all`, or `--sync-deletions`) without verification.

Every command is instrumented and traces are sent to [Logfire](https://logfire.pydantic.dev/). The MCP server can help you see what happened in each run, including HTTP requests and responses.

## Releasing

To release a new version:
1. Update `version` in `pyproject.toml`
2. Commit the version bump
3. Create and push a tag: `git tag v0.x.x && git push --tags`

The release workflow will run CI, build, create a GitHub release, and publish to PyPI.
