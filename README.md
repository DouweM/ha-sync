# ha-sync

Sync Home Assistant UI configuration to local YAML files and back.

Manage your dashboards, automations, scripts, scenes, and helpers as code. Pull from Home Assistant, edit locally with your favorite editor or agent and push changes back.

## Features

- **Bidirectional sync**: Pull from Home Assistant, push local changes back, or use `sync` for smart merging
- **Git-aware three-way diff**: The base is what ha-sync last synced (else git HEAD), so local and remote changes are told apart — safe to run with a dirty working tree
- **Diff view**: See exactly what changed between local and remote before syncing
- **Validation**: Check YAML syntax and Jinja2 templates before pushing
- **Multiple entity types**: Dashboards, automations, scripts, scenes, and all helper types

### Supported Entity Types

| Type | Description |
|------|-------------|
| Dashboards | Lovelace dashboards (split into view files) |
| Automations | Automation rules |
| Scripts | Script sequences |
| Scenes | Scene configurations |
| Helpers | Input helpers (boolean, number, select, text, datetime, button) |
| Helpers | Timer, counter, schedule helpers |
| Helpers | Template sensors, binary sensors, switches |
| Helpers | Group sensors, binary sensors, lights |
| Helpers | Utility meters, integrations, thresholds, time of day, history stats |

## Installation

```bash
# Install with uv (recommended)
uv tool install ha-sync

# Or with pip
pip install ha-sync
```

### From source

```bash
git clone https://github.com/DouweM/ha-sync.git
cd ha-sync
uv sync
```

## Configuration

Create a `.env` file in your sync directory:

```bash
# Home Assistant URL
HA_URL=http://homeassistant.local:8123

# Long-lived access token from Home Assistant
# Create at: Settings > User > Long-lived access tokens
HA_TOKEN=your_token_here
```

If you installed from source, you can also use the included setup script:

```bash
./setup-env.sh
```

## Quick Start

```bash
# Initialize directory structure
ha-sync init

# Check connection
ha-sync status

# Pull everything from Home Assistant
ha-sync pull

# Make changes to your YAML files...

# See what changed
ha-sync diff

# Push changes back
ha-sync push
```

## Usage

### sync (Recommended)

Bidirectional sync: pulls remote changes, merges with local changes, pushes the result.

```bash
# Sync everything
ha-sync sync

# Sync specific paths
ha-sync sync automations/
ha-sync sync automations/ scripts/
```

The sync command:
- Uses three-way diff (base is what ha-sync last synced, else git HEAD; local from disk; remote from HA)
- Shows remote changes, local changes, and conflicts before doing anything
- Pulls remote-only changes, pushes local-only changes
- Detects conflicts when the same entity changed on both sides
- Supports `--theirs` / `--ours` flags for conflict resolution
- Safe to run with a dirty working tree (no stashing)

### pull

Pull entities from Home Assistant to local YAML files. In a git repo, uses three-way diff to only write remote-changed files — local-only changes are left untouched.

```bash
ha-sync pull                      # Pull all
ha-sync pull automations/         # Pull specific entity types
ha-sync pull automations/turn-on-light.yaml # Pull a specific entity

ha-sync pull --sync-deletions     # Delete local files not in HA
ha-sync pull --dry-run            # Preview without changes
```

### push

Push local YAML files to Home Assistant.

```bash
ha-sync push                      # Push changed files
ha-sync push automations/         # Push specific entity types
ha-sync push automations/turn-on-light.yaml # Push a specific entity
ha-sync push --all                # Push all files, not just changed

ha-sync push --sync-deletions     # Delete remote entities not locally
ha-sync push --dry-run            # Preview without changes
ha-sync push --ours               # Also overwrite what was changed in HA
```

Always shows a preview and asks for confirmation, and pushes exactly what the
preview lists. In a git repo only what changed locally since ha-sync last
synced it is pushed. Anything changed in HA's UI since then is listed and left
alone, and so are conflicts: `diff` shows them, `sync` takes HA's version
(replacing your file), and `--ours` overwrites HA's with your file. A
dashboard is pushed per view: HA's dashboard is sent with only the listed
views, `_meta` and view order replaced, and `_meta` changes (title, icon,
sidebar) are applied too. A changed automation `id` is pushed as a rename.

Exit codes: 0 if everything asked for was pushed (or there was nothing to
push), 1 if anything failed, 2 if not confirmed (including no terminal to
confirm on without `--yes`), 3 if something the paths named was held back
(changed in HA, or on both sides; `--ours` pushes it). `sync` exits 3 too
when a local change would revert one made in HA.

"Since ha-sync last synced it": after every entity it pushes or pulls,
ha-sync records what both sides then had, in `.git/ha-sync/` (per checkout,
never committed). That record is the three-way base for the entity, and
HEAD is the base for anything it hasn't synced yet. So you can push, edit and
push again, or commit before pushing, without either reading as a conflict.
`pull`, `sync` and `diff` use the same base.

### diff

Show differences between local and remote. In a git repo, shows three sections: local changes, remote changes, and conflicts.

```bash
ha-sync diff                      # Diff all
ha-sync diff automations/         # Diff specific entity types
ha-sync diff automations/turn-on-light.yaml # Diff a specific entity
```

### validate

Validate local YAML files.

```bash
ha-sync validate                  # Basic YAML validation
ha-sync validate automations/         # Validate specific entity types
ha-sync validate automations/turn-on-light.yaml # Validate a specific entity

ha-sync validate --check-templates    # Also validate Jinja2 templates against HA
ha-sync validate --check-config   # Check HA config validity
```

Exits 1 on any error; warnings are listed (`--no-warnings` hides them) but
never fail. A template syntax error is always an error. With `-t` (by default
only for changed files; `--all-templates` for all), templates are also checked
against HA: a name nothing defines is an error (a warning in a script, whose
caller may pass it), and so is what HA rejects whatever the values (an unknown
filter or test, a wrong number of arguments). A failure rendering with stub
values for `trigger`, `this`, `variables` and the like is only a warning.

### render

Render a dashboard view as a text preview in the terminal with the actual states
of your entities.

```bash
ha-sync render dashboards/home/00_main.yaml        # Render a view
ha-sync render dashboards/home/00_main.yaml -u bob # Render as a specific user
```

```
═══ • MAIN ═══
  📊 Printer Black toner remaining: 93%

🌡️ CLIMATE
  🌡️ Downstairs: Cooling
  🏋️ Gym: Off

💼 OFFICE
  💨 Carbon Dioxide: 556ppm
  💡 Lights: Off
  🔊 Sonos: paused

🛏️ BEDROOM
  🌀 Fan: On
  🪟 Balcony shade: Open
  🪟 Bathroom shade: Closed

🛡️ SECURITY
  🛡️ Alarm: Armed away

🏠 HOME
  👥 Bob: Away
  ✈️ Traveling: On
```

### Other Commands

```bash
ha-sync template "{{ states('sensor.temperature') }}"  # Test a template
ha-sync search light              # Search for entities
ha-sync state light.living_room   # Get entity state
ha-sync history cover.gate -s 7d  # State changes over a period (read-only)
ha-sync status                    # Show connection status
```

## Directory Structure

After `ha-sync init`, your directory looks like:

```
.
├── automations/              # Automation YAML files
├── scripts/                  # Script YAML files
├── scenes/                   # Scene YAML files
├── dashboards/               # Dashboard directories
│   └── <dashboard-name>/     # Each dashboard gets a directory
│       ├── _meta.yaml        # Dashboard metadata
│       └── 00_<view>.yaml    # View files (prefixed for ordering)
└── helpers/                  # All helper entities
    ├── history_stats/        # History Stats helpers
    ├── input_boolean/        # Input boolean helpers
    ├── input_number/         # Input number helpers
    ├── input_select/         # Input select helpers
    ├── input_text/           # Input text helpers
    ├── input_datetime/       # Input datetime helpers
    ├── input_button/         # Input button helpers
    ├── timer/                # Timer helpers
    ├── counter/              # Counter helpers
    ├── schedule/             # Schedule helpers
    ├── template/             # Template helpers
    │   ├── sensor/           # Template sensors
    │   ├── binary_sensor/    # Template binary sensors
    │   └── switch/           # Template switches
    ├── group/                # Group helpers
    │   ├── sensor/           # Group sensors
    │   ├── binary_sensor/    # Group binary sensors
    │   └── light/            # Group lights
    ├── utility_meter/        # Utility meter helpers
    ├── integration/          # Integration (Riemann sum) helpers
    ├── threshold/            # Threshold helpers
    └── tod/                  # Time of Day helpers
```

## File Names

Files are named after what identifies the entity, so they don't move when a
display name changes:

- Scripts and input helpers (`input_boolean`, `timer`, ...): their id.
- Automations and scenes: their alias / name (their ids are opaque); the id is
  inside the file.
- Config entry helpers (template, group, utility meter, ...): their entity's
  object id (`sensor.douwe_where` -> `douwe_where.yaml`), or the name while
  they have no entity id yet. `switch_as_x` helpers are named after their
  display name, since their entity id is the wrapped device's.

`pull`, `sync` and `push` first move any config entry helper file that isn't
named that way (listed in the preview, confirmed with the rest), so a checkout
converges in one go. Changing the `id` in a file renames the entity in HA on
push: automations, scripts and scenes are created under the new id before the old is
deleted, and input helpers are recreated (HA derives their id from the name,
so set a name that slugifies to the new id).

Some config entry helpers have multi-step options flows (a
`generic_thermostat`'s presets): the steps after the first are stored under
`steps:`, keyed by step id, and pushed step by step.

## Workflow Tips

### Git Integration

ha-sync works great with git. A typical workflow:

```bash
# Start fresh
git checkout main
git pull

# Sync with Home Assistant (pulls remote changes, pushes local changes)
ha-sync sync
git add -A && git commit -m "Sync with HA"

# Make your changes...

# Review and push
ha-sync diff
ha-sync push

# Commit the final state
git add -A && git commit -m "Update automations"
```

### Using sync for Day-to-Day

The `sync` command handles the common case where you've made changes both locally and in the HA UI:

```bash
ha-sync sync
```

This uses three-way diff to detect what changed locally vs remotely since each entity was last synced. Remote-only changes are pulled, local-only changes are pushed, and conflicts are shown for resolution.

## Development

```bash
# Install dev dependencies
uv sync --group dev

# Run tests
uv run pytest

# Type checking
uv run pyright

# Linting
uv run ruff check src/
uv run ruff format src/
```

## Built with Claude

This project was built with [Claude](https://claude.ai/) and [Claude Code](https://claude.ai/claude-code).

## License

MIT - see [LICENSE](LICENSE) for details.
