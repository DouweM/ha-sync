This is a CLI tool `ha-sync` that syncs Home Assistant UI configuration (dashboards, automations, helpers, etc.) to/from local YAML files.

It uses Python, Typer, Rich, Pydantic, and Logfire.
You should use uv, ruff, pyright, and pytest.

Key commands (all accept multiple paths, e.g., `automations/ scripts/`):
- `sync [PATHS...]`: Bidirectional sync using three-way diff (base/local/remote). Pulls remote changes, pushes local changes, detects conflicts. Supports `--theirs`/`--ours` for conflict resolution.
- `pull [PATHS...]`: Pull from HA. Uses three-way diff in git repos to preserve local changes in non-conflicting files (no stashing needed).
- `push [PATHS...]`: Push local changes to HA. Pushes exactly what the preview lists, only for the paths given. Changes made in HA since the last sync are listed, not reverted (`--ours` overrides). Always asks confirmation. Exit 0 done, 1 on errors, 2 if not confirmed, 3 if something was held back.
- `diff [PATHS...]`: Show differences. Uses three-way diff in git repos (local changes / remote changes / conflicts).
- `validate [PATHS...] [-t]`: Validate YAML. Use `-t` to also validate templates against HA. Exit 1 only on errors (syntax; undefined names outside scripts; what HA rejects whatever the values); warnings (stub-value render failures, undefined names in scripts) never fail.
- `render <VIEW_PATH> [-u USER]`: Render a dashboard view as CLI text. Always pass `-u Douwe`. Use when asked to "show" or "render" a dashboard. If icons are missing or display incorrectly, fix the `ICON_EMOJI` mapping in `src/ha_sync/render.py` first - don't assume the dashboard YAML needs icon specifications.

How it works (keep these in mind when changing it):
- Three-way base: what ha-sync last pushed/pulled per entity, recorded in `.git/ha-sync/` (`src/ha_sync/state.py`), else git HEAD. pull, sync, push and diff all use it.
- File names (`src/ha_sync/sync/helper_files.py` for config entry helpers): scripts and input helpers by id, automations and scenes by alias/name, config entry helpers by their entity's object id, except `switch_as_x` by display name. pull/sync/push run a rename pass first that moves config entry helper files to those names (previewed, confirmed).
- An `id` changed in a file is a rename: created under the new id, then the old deleted.
- Multi-step options flows (e.g. generic_thermostat presets): steps after the first live under `steps: {<step_id>: {...}}` in the helper file.
- Tests are unit tests against mocked HA clients: `uv run pytest -q`.

Don't run `ha-sync` in the current directory, always use a temp dir if you want to test something. NEVER use destructive commands (e.g. `push`, `--all`, or `--sync-deletions`) without verification.

Every command is instrumented and traces are sent to [Logfire](https://logfire.pydantic.dev/). The MCP server can help you see what happened in each run, including HTTP requests and responses.

## Releasing

To release a new version:
1. Update `version` in `pyproject.toml`
2. Commit the version bump
3. Create and push a tag: `git tag v0.x.x && git push --tags`

The release workflow will run CI, build, create a GitHub release, and publish to PyPI.
