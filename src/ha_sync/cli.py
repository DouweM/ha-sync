"""CLI interface for ha-sync."""

import asyncio
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import logfire
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from ha_sync import __version__
from ha_sync.client import HAClient
from ha_sync.config import SyncConfig, get_config
from ha_sync.state import SyncState
from ha_sync.sync import (
    AutomationSyncer,
    DashboardSyncer,
    GroupSyncer,
    HelperSyncer,
    SceneSyncer,
    ScriptSyncer,
    TemplateSyncer,
)
from ha_sync.sync.base import BaseSyncer, DiffItem, SyncResult
from ha_sync.sync.config_entries import (
    CONFIG_ENTRY_HELPER_DOMAINS,
    ConfigEntrySyncer,
    discover_helper_domains,
)
from ha_sync.sync.dashboards import META_UNIT, ORDER_UNIT, ViewKeyCollision
from ha_sync.sync.three_way import ThreeWayDiffItem, ThreeWayDiffResult, compute_three_way_diff
from ha_sync.utils import (
    dump_yaml,
    git_has_commits,
    is_git_repo,
)
from ha_sync.validation import (
    Kind,
    TemplateRef,
    collect_templates,
    config_entry_helper_errors,
    find_template_conditions,
    render_templates,
    template_syntax_error,
)

# Configure logfire (must be after imports to ensure proper instrumentation)
logfire.configure(service_name="ha-sync", send_to_logfire="if-token-present", console=False)
logfire.instrument_httpx(capture_all=True)

app = typer.Typer(
    name="ha-sync",
    help="Sync Home Assistant UI config to/from local YAML files.",
    no_args_is_help=True,
)
# Off a terminal (an agent, a pipe), don't wrap at 80 columns: one finding per line
console = Console(soft_wrap=not sys.stdout.isatty())


# (syncer, remote changes, conflicts, remote to pull from, local files not in HA)
type SyncerDiff = tuple[
    "BaseSyncer", list[ThreeWayDiffItem], list[ThreeWayDiffItem], dict[str, dict], int
]


# WebSocket-based helper types (under helpers/)
WEBSOCKET_HELPER_TYPES = {
    "input_boolean",
    "input_number",
    "input_select",
    "input_text",
    "input_datetime",
    "input_button",
    "timer",
    "schedule",
    "counter",
}


@dataclass
class SyncerSpec:
    """Specification for a syncer with optional file filter."""

    syncer_class: type[BaseSyncer]
    file_filter: Path | None = None
    # For ConfigEntrySyncer, we need to know the domain
    domain: str | None = None


def resolve_path_to_syncers(
    path: str | None,
    config: SyncConfig,
    discovered_domains: set[str] | None = None,
) -> list[SyncerSpec]:
    """Resolve a path argument to syncer specifications.

    Args:
        path: File path or directory path (e.g., "automations/", "helpers/template/sensor/")
        config: Sync configuration
        discovered_domains: Pre-discovered config entry helper domains

    Returns:
        List of SyncerSpec with syncer class and optional file filter
    """
    if path is None:
        # No path = all syncers
        specs: list[SyncerSpec] = [
            SyncerSpec(DashboardSyncer),
            SyncerSpec(AutomationSyncer),
            SyncerSpec(ScriptSyncer),
            SyncerSpec(SceneSyncer),
            SyncerSpec(HelperSyncer),
            SyncerSpec(TemplateSyncer),
            SyncerSpec(GroupSyncer),
        ]
        # Add config entry syncers for discovered domains
        domains = discovered_domains or CONFIG_ENTRY_HELPER_DOMAINS
        for domain in sorted(domains):
            specs.append(SyncerSpec(ConfigEntrySyncer, domain=domain))
        return specs

    # Normalize path (remove trailing slashes, handle relative paths)
    path_obj = Path(path.rstrip("/"))
    parts = path_obj.parts

    if not parts:
        # Empty path = all syncers
        return resolve_path_to_syncers(None, config, discovered_domains)

    top_level = parts[0]

    # Map top-level directories to syncers
    if top_level == "dashboards":
        file_filter = path_obj if len(parts) > 1 else None
        return [SyncerSpec(DashboardSyncer, file_filter=file_filter)]

    elif top_level == "automations":
        file_filter = path_obj if len(parts) > 1 else None
        return [SyncerSpec(AutomationSyncer, file_filter=file_filter)]

    elif top_level == "scripts":
        file_filter = path_obj if len(parts) > 1 else None
        return [SyncerSpec(ScriptSyncer, file_filter=file_filter)]

    elif top_level == "scenes":
        file_filter = path_obj if len(parts) > 1 else None
        return [SyncerSpec(SceneSyncer, file_filter=file_filter)]

    elif top_level == "helpers":
        if len(parts) == 1:
            # helpers/ = all helper syncers
            specs = [
                SyncerSpec(HelperSyncer),
                SyncerSpec(TemplateSyncer),
                SyncerSpec(GroupSyncer),
            ]
            domains = discovered_domains or CONFIG_ENTRY_HELPER_DOMAINS
            for domain in sorted(domains):
                specs.append(SyncerSpec(ConfigEntrySyncer, domain=domain))
            return specs

        helper_type = parts[1]

        # WebSocket-based helpers (input_*, timer, counter, schedule)
        if helper_type in WEBSOCKET_HELPER_TYPES:
            file_filter = path_obj if len(parts) > 2 else None
            return [SyncerSpec(HelperSyncer, file_filter=file_filter)]

        # Template helpers
        elif helper_type == "template":
            file_filter = path_obj if len(parts) > 2 else None
            return [SyncerSpec(TemplateSyncer, file_filter=file_filter)]

        # Group helpers
        elif helper_type == "group":
            file_filter = path_obj if len(parts) > 2 else None
            return [SyncerSpec(GroupSyncer, file_filter=file_filter)]

        # Config entry helpers (integration, utility_meter, threshold, tod, etc.)
        else:
            file_filter = path_obj if len(parts) > 2 else None
            return [SyncerSpec(ConfigEntrySyncer, file_filter=file_filter, domain=helper_type)]

    else:
        # Unknown path - try to be helpful
        console.print(f"[red]Unknown path:[/red] {path}")
        console.print(
            "[dim]Valid paths: dashboards/, automations/, scripts/, scenes/, helpers/[/dim]"
        )
        raise typer.Exit(1)


def create_syncers_from_specs(
    specs: list[SyncerSpec],
    client: HAClient,
    config: SyncConfig,
) -> list[tuple[BaseSyncer, Path | None]]:
    """Create syncer instances from specs.

    Returns:
        List of (syncer, file_filter) tuples
    """
    result: list[tuple[BaseSyncer, Path | None]] = []
    for spec in specs:
        if spec.syncer_class == ConfigEntrySyncer:
            syncer = ConfigEntrySyncer(client, config, spec.domain or "")
        else:
            syncer = spec.syncer_class(client, config)
        result.append((syncer, spec.file_filter))
    return result


async def get_syncers_for_path(
    client: HAClient,
    config: SyncConfig,
    path: str | None,
) -> list[tuple[BaseSyncer, Path | None]]:
    """Get syncers for a path, auto-discovering config entry helper domains.

    Returns:
        List of (syncer, file_filter) tuples
    """
    # Discover helper domains if needed
    discovered: set[str] | None = None
    if path is None or path.rstrip("/") == "helpers":
        discovered = await discover_helper_domains(client)

    specs = resolve_path_to_syncers(path, config, discovered)
    return create_syncers_from_specs(specs, client, config)


async def get_syncers_for_paths(
    client: HAClient,
    config: SyncConfig,
    paths: list[str] | None,
) -> list[tuple[BaseSyncer, list[Path] | None]]:
    """Get syncers for multiple paths, grouping file filters by syncer.

    Returns:
        List of (syncer, file_filters) tuples where file_filters is None if no filtering needed
    """
    if paths is None or len(paths) == 0:
        # No paths = all syncers, no filtering
        single_result = await get_syncers_for_path(client, config, None)
        return [(syncer, None) for syncer, _ in single_result]

    # Discover helper domains if any path needs it
    discovered: set[str] | None = None
    if any(p is None or p.rstrip("/") == "helpers" for p in paths):
        discovered = await discover_helper_domains(client)

    # Collect all specs and group by syncer key
    from collections import defaultdict

    # Key: (syncer_class, domain) -> list of file_filters
    syncer_filters: dict[tuple[type[BaseSyncer], str | None], list[Path]] = defaultdict(list)
    syncer_has_no_filter: set[tuple[type[BaseSyncer], str | None]] = set()

    for path in paths:
        specs = resolve_path_to_syncers(path, config, discovered)
        for spec in specs:
            key = (spec.syncer_class, spec.domain)
            if spec.file_filter:
                syncer_filters[key].append(spec.file_filter)
            else:
                # This syncer was requested without a filter (e.g., "automations/")
                syncer_has_no_filter.add(key)

    # Build result: for each syncer, use filters only if ALL requests had filters
    result: list[tuple[BaseSyncer, list[Path] | None]] = []
    state: SyncState | Literal[False] | None = None
    seen_keys: set[tuple[type[BaseSyncer], str | None]] = set()

    for key in list(syncer_filters.keys()) + list(syncer_has_no_filter):
        if key in seen_keys:
            continue
        seen_keys.add(key)

        syncer_class, domain = key
        if syncer_class == ConfigEntrySyncer:
            syncer = ConfigEntrySyncer(client, config, domain or "")
        else:
            syncer = syncer_class(client, config)

        # If this syncer was ever requested without a filter, don't filter
        if key in syncer_has_no_filter:
            result.append((syncer, None))
        else:
            # Files named one by one: read only what they hold from HA, and
            # what they held when ha-sync last synced them.
            if state is None:
                state = SyncState.for_checkout(config.url) or False
            if state:
                syncer.recorded_ids_lookup = _recorded_ids_lookup(state, syncer)
            syncer.limit_remote_to_files(syncer_filters[key])
            result.append((syncer, syncer_filters[key]))

    return result


def _recorded_ids_lookup(state: SyncState, syncer: BaseSyncer) -> Callable[[Path], set[str]]:
    """file -> the ids ha-sync last pushed from that file (see previous_ids).

    An `id` changed and committed but never pushed is no longer in the file
    or at HEAD; only the record still knows the id HA has for that file.
    """

    def lookup(path: Path) -> set[str]:
        return {
            key
            for key, value in state.recorded(syncer).items()
            if isinstance(value, dict) and value.get("_filename") == path.name
        }

    return lookup


@app.command()
def init() -> None:
    """Initialize ha-sync directory structure and check configuration."""
    with logfire.span("ha-sync init"):
        config = get_config()

        # Create directory structure
        config.ensure_dirs()
        console.print(
            "[green]Created[/green] directory structure (dashboards/, automations/, etc.)"
        )

        # Check .env configuration
        if config.url:
            console.print(f"[green]HA_URL found in .env:[/green] {config.url}")
        else:
            console.print("[yellow]HA_URL not set in .env[/yellow]")

        if config.token:
            console.print("[green]HA_TOKEN found in .env[/green]")
        else:
            console.print("[yellow]HA_TOKEN not set in .env[/yellow]")

        if not config.url or not config.token:
            console.print()
            console.print("[dim]Add HA_URL and HA_TOKEN to a .env file in this directory[/dim]")


@app.command()
def status() -> None:
    """Show connection status and sync state."""
    with logfire.span("ha-sync status"):
        config = get_config()

        table = Table(title="Configuration")
        table.add_column("Setting", style="cyan")
        table.add_column("Value")

        table.add_row("HA URL", config.url or "[red]Not set[/red]")
        table.add_row("HA Token", "[green]Set[/green]" if config.token else "[red]Not set[/red]")

        console.print(table)

        # Try to connect
        if config.url and config.token:
            console.print()
            console.print("[dim]Testing connection...[/dim]")
            try:
                asyncio.run(_test_connection(config))
                console.print("[green]Connected successfully[/green]")
            except Exception as e:
                console.print(f"[red]Connection failed:[/red] {e}")
        else:
            console.print()
            console.print("[dim]Set HA_URL and HA_TOKEN in .env to enable connection[/dim]")


async def _test_connection(config: SyncConfig) -> None:
    """Test connection to Home Assistant."""
    async with HAClient(config.url, config.token) as client:
        await client.get_config()


@app.command()
def validate(
    paths: Annotated[
        list[str] | None,
        typer.Argument(help="Paths to validate (e.g., automations/, helpers/template/)"),
    ] = None,
    check_templates: Annotated[
        bool,
        typer.Option("--check-templates", "-t", help="Validate Jinja2 templates against HA"),
    ] = False,
    check_config: Annotated[
        bool,
        typer.Option("--check-config", "-c", help="Check HA config validity"),
    ] = False,
    diff_only: Annotated[
        bool,
        typer.Option(
            "--diff-only/--all-templates",
            "-d/-a",
            help="Only check templates from changed files (default) or all templates",
        ),
    ] = True,
    show_warnings: Annotated[
        bool,
        typer.Option("--warnings/--no-warnings", help="List warnings (they never fail)"),
    ] = True,
) -> None:
    """Validate local YAML files for errors."""
    with logfire.span("ha-sync validate", paths=paths):
        _validate_impl(paths, check_templates, check_config, diff_only, show_warnings)


def _validate_impl(
    paths: list[str] | None,
    check_templates: bool,
    check_config: bool,
    diff_only: bool,
    show_warnings: bool = True,
) -> None:
    """Implementation of validate command."""

    from ha_sync.utils import load_yaml, relative_path

    config = get_config()
    errors: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []
    templates_to_check: list[TemplateRef] = []
    files_checked = 0

    # Resolve paths to determine what to validate
    all_specs: list[SyncerSpec] = []
    for path in paths or [None]:
        all_specs.extend(resolve_path_to_syncers(path, config, None))
    # Deduplicate syncer classes
    syncer_classes = {spec.syncer_class for spec in all_specs}
    # A file is validated when it is, or is under, one of the paths given (each path on
    # its own: `helpers/ automations/a.yaml` checks all helpers and that one automation)
    path_filters = [Path(p).as_posix() for p in paths or []]
    # `.` (or no path) is everything; other paths given beside it are still checked
    validate_all = not path_filters or "." in path_filters
    path_filters = [f for f in path_filters if f != "."]
    matched_filters: set[str] = set()

    # Get changed files if diff_only mode
    changed_files: set[str] = set()
    if check_templates and diff_only and config.url and config.token:
        console.print("[dim]Getting diff to find changed files...[/dim]")
        diff_items = asyncio.run(_get_diff_items(config, paths))
        for item in diff_items:
            # Collect file paths from changed items
            if item.status in ("added", "modified", "renamed") and item.file_path:
                changed_files.add(item.file_path)

    def validate_yaml_file(
        file_path: Path,
        kind: Kind,
        required_fields: list[str] | None = None,
        check: Callable[[dict[str, Any]], list[str]] | None = None,
    ) -> None:
        """Validate a single YAML file."""
        nonlocal files_checked
        files_checked += 1

        rel_path = relative_path(file_path)

        try:
            data = load_yaml(file_path)
        except Exception as e:
            errors.append((rel_path, f"YAML parse error: {e}"))
            return
        if data is None:
            warnings.append((rel_path, "Empty file"))
            return
        if not isinstance(data, dict):
            errors.append((rel_path, "Root must be a dictionary"))
            return

        # Check required fields
        if required_fields:
            for field in required_fields:
                if field not in data:
                    errors.append((rel_path, f"Missing required field: '{field}'"))

        if check:
            errors.extend((rel_path, error) for error in check(data))

        # Check template syntax locally; the ones that parse can be rendered against HA
        for ref in collect_templates(data, rel_path, kind):
            syntax_error = template_syntax_error(ref.template)
            if syntax_error:
                errors.append((ref.location, syntax_error))
            else:
                templates_to_check.append(ref)

    def check_dashboard_view(data: dict[str, Any]) -> list[str]:
        return [
            f"{location}: 'condition: template' is not a frontend condition (in visibility "
            "it blanks the whole view); use a template binary sensor and 'condition: state'"
            for location in find_template_conditions(data)
        ]

    console.print("[bold]Validating local files...[/bold]\n")

    def should_validate_file(file_path: Path) -> bool:
        """Check if file is, or is under, any of the paths given."""
        rel = Path(relative_path(file_path)).as_posix()
        matches = {
            f
            for f in path_filters
            if rel == f or rel.startswith(f + "/") or file_path.as_posix().endswith("/" + f)
        }
        matched_filters.update(matches)
        return validate_all or bool(matches)

    # Validate automations
    if AutomationSyncer in syncer_classes:
        for yaml_file in sorted(config.automations_path.glob("*.yaml")):
            if should_validate_file(yaml_file):
                validate_yaml_file(yaml_file, "automation", required_fields=["id", "alias"])

    # Validate scripts
    if ScriptSyncer in syncer_classes:
        for yaml_file in sorted(config.scripts_path.glob("*.yaml")):
            if should_validate_file(yaml_file):
                validate_yaml_file(yaml_file, "script")

    # Validate scenes
    if SceneSyncer in syncer_classes:
        for yaml_file in sorted(config.scenes_path.glob("*.yaml")):
            if should_validate_file(yaml_file):
                validate_yaml_file(yaml_file, "scene", required_fields=["id"])

    # Validate dashboards
    if DashboardSyncer in syncer_classes and config.dashboards_path.exists():
        for dashboard_dir in sorted(config.dashboards_path.iterdir()):
            if dashboard_dir.is_dir():
                for yaml_file in sorted(dashboard_dir.glob("*.yaml")):
                    if should_validate_file(yaml_file):
                        is_view = yaml_file.name != "_meta.yaml"
                        validate_yaml_file(
                            yaml_file,
                            "dashboard",
                            check=check_dashboard_view if is_view else None,
                        )

    # Validate helpers (WebSocket-based)
    if HelperSyncer in syncer_classes:
        for helper_type in sorted(WEBSOCKET_HELPER_TYPES):
            helper_path = config.helpers_path / helper_type
            if helper_path.exists():
                for yaml_file in sorted(helper_path.glob("*.yaml")):
                    if should_validate_file(yaml_file):
                        validate_yaml_file(yaml_file, "helper", required_fields=["id", "name"])

    # Validate template helpers (now under helpers/template/)
    if TemplateSyncer in syncer_classes:
        template_path = config.helpers_path / "template"
        if template_path.exists():
            for subtype_dir in sorted(template_path.iterdir()):
                if subtype_dir.is_dir():
                    for yaml_file in sorted(subtype_dir.glob("*.yaml")):
                        if should_validate_file(yaml_file):
                            # entry_id is optional for new files (generated by HA on push)
                            validate_yaml_file(yaml_file, "helper", required_fields=["name"])

    # Validate group helpers (now under helpers/group/)
    if GroupSyncer in syncer_classes:
        group_path = config.helpers_path / "group"
        if group_path.exists():
            for subtype_dir in sorted(group_path.iterdir()):
                if subtype_dir.is_dir():
                    for yaml_file in sorted(subtype_dir.glob("*.yaml")):
                        if should_validate_file(yaml_file):
                            # entry_id is optional for new files (generated by HA on push)
                            validate_yaml_file(yaml_file, "helper", required_fields=["name"])

    # Validate config entry helpers (helpers/utility_meter/, helpers/tod/, ...)
    for domain in _config_entry_domains_to_validate(paths, all_specs, config):
        for yaml_file in sorted((config.helpers_path / domain).glob("*.yaml")):
            if should_validate_file(yaml_file):
                validate_yaml_file(yaml_file, "helper", check=config_entry_helper_errors)

    # A path that matched nothing is a typo, not a clean bill of health
    for path_filter in path_filters:
        if path_filter in matched_filters:
            continue
        if Path(path_filter).is_dir():
            # An existing directory with nothing in it yet is fine, just empty
            console.print(f"[dim]{path_filter}: no files[/dim]")
        else:
            errors.append((path_filter, "No files to validate at this path"))

    # Validate templates against HA if requested
    template_errors: list[tuple[str, str]] = []
    template_warnings: list[tuple[str, str]] = []
    templates_checked = 0
    if check_templates and templates_to_check:
        if not config.url or not config.token:
            console.print("[yellow]Skipping template validation (no HA connection)[/yellow]")
        else:
            total = len(templates_to_check)
            if diff_only:
                # Only templates in files that differ from HA; nothing changed, nothing to do
                templates_to_check = _templates_in_changed_files(templates_to_check, changed_files)
                if not changed_files:
                    console.print(
                        "[dim]No changed files, so no templates to render "
                        "(use -a to render all)[/dim]"
                    )
                elif not templates_to_check:
                    console.print("[dim]No templates in changed files[/dim]")
                else:
                    console.print(
                        f"[dim]Checking {len(templates_to_check)} templates "
                        f"(filtered from {total} total)[/dim]"
                    )

            if templates_to_check:
                count = len(templates_to_check)
                console.print(f"[dim]Rendering {count} templates against HA...[/dim]")
                template_errors, template_warnings = asyncio.run(
                    _validate_templates(config, templates_to_check)
                )
                templates_checked = count

    # Check HA config if requested
    if check_config and config.url and config.token:
        console.print("[dim]Checking Home Assistant config...[/dim]")
        try:
            result = asyncio.run(_check_ha_config(config))
            if result.get("result") == "valid":
                console.print("[green]✓[/green] Home Assistant config is valid")
            else:
                errs = result.get("errors", [])
                console.print(f"[red]✗[/red] Home Assistant config errors: {errs}")
        except Exception as e:
            console.print(f"[red]Could not check HA config:[/red] {e}")

    # Report: warnings first, errors last, then the summary
    all_warnings = warnings + template_warnings
    all_errors = errors + template_errors
    if all_warnings and show_warnings:
        console.print("\n[yellow]Warnings:[/yellow]")
        if template_warnings:
            console.print(
                "[dim]Template warnings come from rendering with stub variables, so the "
                "failure may never happen for real.[/dim]"
            )
        for location, warning in all_warnings:
            console.print(f"  [yellow]![/yellow] {location}: {warning}")
    if all_errors:
        console.print("\n[red]Errors:[/red]")
        for location, error in all_errors:
            console.print(f"  [red]✗[/red] {location}: {error}")

    summary = f"Checked {files_checked} files"
    if templates_checked:
        summary += f", rendered {templates_checked} templates against HA"
    summary += f": {len(all_errors)} error(s), {len(all_warnings)} warning(s)"
    if all_warnings and not show_warnings:
        summary += " (hidden)"
    color = "red" if all_errors else "yellow" if all_warnings else "green"
    console.print(f"\n[bold {color}]{summary}[/bold {color}]")
    if all_errors:
        raise typer.Exit(1)
    if not all_warnings:
        console.print("[green]All files valid[/green]")


def _config_entry_domains_to_validate(
    paths: list[str] | None, specs: list[SyncerSpec], config: SyncConfig
) -> list[str]:
    """Config entry helper dirs to validate.

    The domains the paths name, plus, for all of helpers/, any helpers/<domain>/ that
    no other syncer covers (a domain ha-sync doesn't know yet still gets its YAML checked).
    """
    domains = {
        spec.domain for spec in specs if spec.syncer_class is ConfigEntrySyncer and spec.domain
    }
    whole_helpers = not paths or any(p.rstrip("/") in ("", "helpers") for p in paths)
    if whole_helpers and config.helpers_path.exists():
        covered = WEBSOCKET_HELPER_TYPES | {"template", "group"}
        domains |= {
            d.name for d in config.helpers_path.iterdir() if d.is_dir() and d.name not in covered
        }
    return sorted(d for d in domains if (config.helpers_path / d).is_dir())


def _templates_in_changed_files(
    templates: list[TemplateRef], changed_files: set[str]
) -> list[TemplateRef]:
    """Templates in files that are, or are under, a changed path."""

    def in_changed(file_path: str) -> bool:
        return any(
            file_path == changed or file_path.startswith(changed.rstrip("/") + "/")
            for changed in changed_files
        )

    return [t for t in templates if in_changed(t.file)]


async def _validate_templates(
    config: SyncConfig, templates: list[TemplateRef]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Render templates against Home Assistant with stub variables, in parallel.

    Returns (errors, warnings) as (location, message). Errors are what HA rejects
    whatever the variables hold (unknown filter or test, missing import); a runtime
    failure on stub values is a warning.
    """
    async with HAClient(config.url, config.token) as client:
        return await render_templates(client, templates)


async def _check_ha_config(config: SyncConfig) -> dict:
    """Check Home Assistant configuration validity."""
    async with HAClient(config.url, config.token) as client:
        return await client.check_config()


async def _get_diff_items(config: SyncConfig, paths: list[str] | None) -> list[DiffItem]:
    """Get diff items for the specified paths."""
    items: list[DiffItem] = []
    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)
        for syncer, file_filters in syncers_with_filters:
            syncer_items = _read_items(syncer, await syncer.diff())
            # Filter items if file_filters is set
            if file_filters:
                syncer_items = [
                    item
                    for item in syncer_items
                    if item.file_path
                    and any(_matches_filter(item.file_path, f) for f in file_filters)
                ]
            items.extend(syncer_items)
    return items


def _matches_filter(file_path: str, file_filter: Path) -> bool:
    """Whether a path filter names this file, by whole path components.

    - A directory filter matches what is under it: `automations` matches
      `automations/foo.yaml`, but `helpers/input_text/next_flight` matches
      neither `next_flight_time.yaml` nor anything but itself and what's
      under it.
    - A file filter matches that file exactly; a filter without the `.yaml`
      suffix also names `<filter>.yaml`.
    - A file filter inside a directory item's path matches it: dashboards are
      diffed two-way as one directory (`dashboards/welcome`), and
      `dashboards/welcome/00_oasis.yaml` is in it.
    """
    path_parts = Path(file_path).parts
    filter_parts = file_filter.parts
    if not filter_parts:
        return True

    if path_parts[: len(filter_parts)] == filter_parts:
        return True
    if not file_filter.suffix and path_parts == (*filter_parts[:-1], f"{filter_parts[-1]}.yaml"):
        return True

    # A file within a directory item (two-way dashboard items)
    file_path_obj = Path(file_path)
    if file_filter.suffix and not file_path_obj.suffix:
        return file_filter.parent.parts == path_parts

    return False


def _record_file_states(diff_items: list[DiffItem]) -> dict[str, float]:
    """Record the modification times of files in diff_items.

    This is used for staleness detection - we record the state when diff is computed,
    then check if files changed before executing the push.

    Args:
        diff_items: List of diff items to record states for

    Returns:
        Dict mapping file paths to their mtime (modification time)
    """
    states: dict[str, float] = {}
    for item in diff_items:
        if item.file_path:
            file_path = Path(item.file_path)
            if file_path.exists():
                states[item.file_path] = file_path.stat().st_mtime
    return states


def _check_file_staleness(recorded_states: dict[str, float]) -> list[str]:
    """Check if any files have changed since their states were recorded.

    Args:
        recorded_states: Dict mapping file paths to their recorded mtime

    Returns:
        List of file paths that have changed (stale files)
    """
    stale_files: list[str] = []
    for file_path_str, recorded_mtime in recorded_states.items():
        file_path = Path(file_path_str)
        if file_path.exists():
            current_mtime = file_path.stat().st_mtime
            if current_mtime != recorded_mtime:
                stale_files.append(file_path_str)
        else:
            # File was deleted - this is also a change
            stale_files.append(file_path_str)
    return stale_files


def _display_diff_items(
    items: list[DiffItem], direction: str = "push", moved: dict[str, str] | None = None
) -> None:
    """Display diff items with content diffs for modified items.

    Args:
        items: List of diff items to display
        direction: "push" (local -> remote) or "pull" (remote -> local)
        moved: Files the rename pass moves first (see `_moved_paths`), shown
            as `old -> new`.
    """
    import difflib

    if not items:
        console.print("[dim]No changes[/dim]")
        return

    status_colors = {
        "added": "green",
        "modified": "yellow",
        "deleted": "red",
        "renamed": "blue",
    }

    # For pull, swap the semantics: "added" means remote has it, local doesn't
    # "deleted" means local has it, remote doesn't
    if direction == "pull":
        status_labels = {
            "added": "create",  # Will create locally
            "modified": "update",  # Will update locally
            "deleted": "delete",  # Will delete locally (if --sync-deletions)
            "renamed": "rename",
        }
    else:
        status_labels = {
            "added": "create",  # Will create remotely
            "modified": "update",  # Will update remotely
            "deleted": "delete",  # Will delete remotely (if --sync-deletions)
            "renamed": "rename",
        }

    for item in sorted(items, key=lambda x: (x.status, x.file_path or x.entity_id)):
        color = status_colors.get(item.status, "white")
        label = status_labels.get(item.status, item.status)
        display_path = _display_path(item.file_path, item.entity_id, moved)
        if item.status == "renamed" and item.new_id and item.new_id not in display_path:
            display_path += f" ({item.entity_id} -> {item.new_id})"

        console.print(f"[{color}]{label}[/{color}] {display_path}")

        # Show diff for modified items
        if item.status == "modified" and item.local and item.remote:
            if direction == "pull":
                # Pull: remote -> local, show what local will become
                from_yaml = dump_yaml(item.local).splitlines(keepends=True)
                to_yaml = dump_yaml(item.remote).splitlines(keepends=True)
                from_label, to_label = "local", "remote"
            else:
                # Push: local -> remote, show what remote will become
                from_yaml = dump_yaml(item.remote).splitlines(keepends=True)
                to_yaml = dump_yaml(item.local).splitlines(keepends=True)
                from_label, to_label = "remote", "local"

            diff_lines = list(
                difflib.unified_diff(
                    from_yaml,
                    to_yaml,
                    fromfile=from_label,
                    tofile=to_label,
                    lineterm="",
                )
            )

            if diff_lines:
                for line in diff_lines:
                    line = line.rstrip("\n")
                    if line.startswith("+++") or line.startswith("---"):
                        console.print(f"  [dim]{line}[/dim]")
                    elif line.startswith("@@"):
                        console.print(f"  [cyan]{line}[/cyan]")
                    elif line.startswith("+"):
                        console.print(f"  [green]{line}[/green]")
                    elif line.startswith("-"):
                        console.print(f"  [red]{line}[/red]")
                    else:
                        console.print(f"  [dim]{line}[/dim]")

        # Show content for added items
        elif item.status == "added":
            content = item.remote if direction == "pull" else item.local
            if content:
                content_yaml = dump_yaml(content)
                for line in content_yaml.splitlines():
                    console.print(f"  [green]+{line}[/green]")

        # Show content for deleted items
        elif item.status == "deleted":
            content = item.local if direction == "pull" else item.remote
            if content:
                content_yaml = dump_yaml(content)
                for line in content_yaml.splitlines():
                    console.print(f"  [red]-{line}[/red]")

        console.print()  # Blank line between items


# Exit code when nothing was done because it wasn't confirmed (1 is an error).
EXIT_ABORTED = 2


def _ask_confirmation(action: str = "proceed") -> bool:
    """Ask user for confirmation.

    Args:
        action: Description of what will happen (e.g., "proceed", "push changes")

    Returns:
        True if user confirms, False otherwise
    """
    try:
        response = console.input(f"[bold]Do you want to {action}?[/bold] [y/N] ")
        return response.lower() in ("y", "yes")
    except EOFError:
        console.print()
        console.print("[red]No answer (no terminal?): pass --yes to go ahead without asking.[/red]")
        return False
    except KeyboardInterrupt:
        console.print()
        return False


def _confirm_or_abort(action: str) -> None:
    """Ask, and exit with EXIT_ABORTED unless the answer is yes.

    An abort isn't a success: a script running this without a terminal (and
    without --yes) must not read "nothing to do" from the exit code.
    """
    if not _ask_confirmation(action):
        console.print("[dim]Aborted[/dim]")
        raise typer.Exit(EXIT_ABORTED)


@app.command()
def pull(
    paths: Annotated[
        list[str] | None,
        typer.Argument(help="Paths to pull (e.g., automations/, helpers/template/)"),
    ] = None,
    sync_deletions: Annotated[
        bool,
        typer.Option("--sync-deletions", help="Delete local files not in Home Assistant"),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be done without making changes"),
    ] = False,
) -> None:
    """Pull entities from Home Assistant to local files.

    In a git repo, uses three-way diff to only write remote-changed entities,
    leaving local-only changes untouched (no stashing needed).
    Outside git, falls back to two-way diff and asks for confirmation.
    """
    with logfire.span("ha-sync pull", paths=paths, dry_run=dry_run, yes=yes):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        in_git = is_git_repo()

        if in_git:
            # Three-way pull: only writes remote-changed entities
            asyncio.run(_pull_three_way(config, paths, dry_run=dry_run, yes=yes))
        else:
            # Two-way pull: local vs HA, previewed and confirmed
            asyncio.run(_pull_two_way(config, paths, sync_deletions, dry_run=dry_run, yes=yes))


async def _pull_three_way(
    config: SyncConfig,
    paths: list[str] | None,
    dry_run: bool = False,
    yes: bool = False,
) -> None:
    """Three-way pull: only write remote-changed entities, leave local-only alone."""
    if dry_run:
        console.print("[cyan]Dry run mode - no changes will be made[/cyan]\n")

    console.print("[bold]Fetching changes from Home Assistant...[/bold]\n")

    state = SyncState.for_checkout(config.url)
    results: list[ThreeWayDiffResult] = []

    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        # First pass: collect all diffs for preview
        syncer_diffs: list[SyncerDiff] = []
        rename_plans: list[RenamePlan] = []

        for syncer, file_filters in syncers_with_filters:
            targets, plan = _plan_renames(syncer, file_filters)
            if plan:
                rename_plans.append(plan)

            base = syncer.get_base_entities()
            local = syncer.get_local_entities()
            remote = await syncer.get_remote_entities()

            fp_fn = _get_file_path_fn(syncer, local, remote)
            tw_result, _ = _compute_syncer_three_way(syncer, base, local, remote, state)
            results.append(tw_result)

            # For pull, we care about:
            # - remote_only items (will be pulled)
            # - conflicts (need resolution)
            remote_items = tw_result.remote_only
            conflicts = tw_result.conflicts

            if file_filters:
                remote_items = _filter_three_way_items(remote_items, file_filters, fp_fn, targets)
                conflicts = _filter_three_way_items(conflicts, file_filters, fp_fn, targets)

            if remote_items or conflicts:
                # Pull is handed only what changed, so it can't tell which
                # files HA lacks; count them here, within the pulled paths.
                deleted = {i.entity_id for i in remote_items if i.remote_status == "deleted"}
                orphans = _orphan_count(syncer, local, remote, file_filters, targets, deleted)
                syncer_diffs.append((syncer, remote_items, conflicts, remote, orphans))

        refused = _print_refused(results)
        if not syncer_diffs and not rename_plans:
            console.print("[dim]No changes to pull[/dim]")
            _exit_on_failure(True, refused)
            return

        # Show preview
        _print_rename_plans(rename_plans)
        moved = _moved_paths(rename_plans)
        all_remote = [item for _, remote_items, _, _, _ in syncer_diffs for item in remote_items]
        all_conflicts = [item for _, _, conflicts, _, _ in syncer_diffs for item in conflicts]

        if all_remote:
            console.print("[bold]Remote changes (will be pulled):[/bold]\n")
            for item in all_remote:
                _print_three_way_item(item, side="remote", moved=moved)
            console.print()

        if all_conflicts:
            console.print("[bold red]Conflicts (will NOT be pulled):[/bold red]\n")
            for item in all_conflicts:
                _print_three_way_item(item, side="both", moved=moved)
            console.print("\n[yellow]Resolve conflicts with sync --theirs or --ours.[/yellow]\n")

        if dry_run:
            _exit_on_failure(True, refused)
            return

        # Ask for confirmation
        if not yes:
            _confirm_or_abort("pull these changes")

        # Second pass: execute. Files move to their ids first, so what is
        # pulled next lands in (and is compared with) the right file.
        renamed_ok = _apply_rename_plans(rename_plans)
        errors = refused

        for syncer, remote_items, _conflicts, remote, orphans in syncer_diffs:
            if not remote_items:
                continue

            console.print(f"\n[bold]Pulling {syncer.entity_type}s...[/bold]")
            errors += await _pull_selected(syncer, remote_items, remote, state)
            _print_orphans(syncer, orphans)

        if state is not None:
            state.save()
        _exit_on_failure(renamed_ok, errors)


def _delete_local_files(syncer: BaseSyncer, items: Sequence[ThreeWayDiffItem | DiffItem]) -> None:
    """Delete local files for entities that were deleted remotely."""
    from ha_sync.sync.base import ConfigEntryBasedSyncer, SimpleEntitySyncer
    from ha_sync.sync.config_entries import ConfigEntrySyncer
    from ha_sync.utils import relative_path

    # Config entry helpers may have just moved to their id's name: look up
    # where each file is now, by entry, rather than where the diff saw it.
    now: dict[str, Path] = {}
    if isinstance(syncer, ConfigEntrySyncer):
        for key, data in syncer.get_local_entities().items():
            now[key] = syncer.local_path / data["_filename"]
    elif isinstance(syncer, ConfigEntryBasedSyncer):
        for key, data in syncer.get_local_entities().items():
            now[key] = syncer._subtype_path(data["subtype"]) / data["_filename"]

    for item in items:
        # Try to find the file from local data (_filename metadata)
        local_data = item.local or getattr(item, "base", None)
        file_path = None

        if item.entity_id in now:
            file_path = now[item.entity_id]
        elif isinstance(syncer, ConfigEntryBasedSyncer):
            # Not on disk any more; the diff's path at least has the subtype dir.
            if item.file_path:
                file_path = Path(item.file_path)
        elif local_data and "_filename" in local_data:
            file_path = syncer.local_path / local_data["_filename"]
        elif item.file_path:
            file_path = Path(item.file_path)
            if not file_path.is_absolute():
                file_path = Path.cwd() / file_path
        elif isinstance(syncer, SimpleEntitySyncer):
            file_path = syncer.local_path / syncer.get_filename(item.entity_id, local_data or {})

        if file_path and file_path.exists():
            rel_path = relative_path(file_path)
            if file_path.is_dir():
                # A dashboard is a directory of view files.
                if not isinstance(syncer, DashboardSyncer):
                    console.print(f"  [red]Error[/red] not deleting directory {rel_path}")
                    continue
                shutil.rmtree(file_path)
            else:
                file_path.unlink()
            console.print(f"  [red]Deleted[/red] {rel_path}")


def _report_errors(result: SyncResult) -> int:
    """Print a syncer's error count, if any, and return it."""
    if result.has_errors:
        console.print(f"  [red]Completed with {len(result.errors)} error(s)[/red]")
    return len(result.errors)


def _exit_on_failure(renamed_ok: bool, errors: int) -> None:
    """Exit 1 when anything failed, so a script (or agent) can tell."""
    if errors:
        console.print(f"\n[red]{errors} error(s); see above.[/red]")
    elif not renamed_ok:
        console.print("\n[yellow]Some files weren't renamed; see above.[/yellow]")
    if errors or not renamed_ok:
        raise typer.Exit(1)


async def _pull_selected(
    syncer: BaseSyncer,
    items: Sequence[ThreeWayDiffItem],
    remote: dict[str, dict[str, Any]],
    state: SyncState | None,
) -> int:
    """Write what HA has for these items (and only these), record it; returns
    the error count.

    A dashboard is written as the local one with just the listed views (and
    `_meta`, and the view order) taken from HA: the views next to them,
    changed in HA or not, stay as they are until they are listed too.
    """
    if isinstance(syncer, DashboardSyncer):
        errors = 0
        local = syncer.get_local_entities()  # fresh: a sync may just have written
        payload: dict[str, dict[str, Any]] = {}
        units = _dashboard_units(items)
        gone: list[ThreeWayDiffItem] = []
        for dir_name, keys in units.items():
            if dir_name not in remote:
                gone.append(next(i for i in items if i.entity_id == dir_name))
                continue
            try:
                payload[dir_name] = syncer.merge_views(
                    local.get(dir_name), remote[dir_name], keys, source_is_local=False
                )
            except ViewKeyCollision as e:
                console.print(f"  [red]Error[/red] {dir_name}: views collide ({e})")
                errors += 1
        if payload:
            result = await syncer.pull(
                sync_deletions=False, dry_run=False, remote=payload, report_orphans=False
            )
            errors += _report_errors(result)
            for dir_name in payload:
                _record_dashboard_units(
                    state, syncer, dir_name, remote[dir_name], units[dir_name], False, result
                )
        if gone:
            from ha_sync.utils import relative_path

            _delete_local_files(
                syncer,
                [
                    DiffItem(
                        i.entity_id,
                        "deleted",
                        file_path=relative_path(syncer.local_path / i.entity_id),
                    )
                    for i in gone
                ],
            )
            if state is not None:
                for item in gone:
                    state.forget_dashboard(syncer, item.entity_id)
        return errors

    to_pull = {
        item.entity_id: remote[item.entity_id]
        for item in items
        if item.remote_status != "deleted" and item.entity_id in remote
    }
    deletions = [item for item in items if item.remote_status == "deleted"]
    errors = 0
    if to_pull:
        result = await syncer.pull(
            sync_deletions=False, dry_run=False, remote=to_pull, report_orphans=False
        )
        errors += _report_errors(result)
        _record_synced(state, syncer, dict(to_pull), result)
    if deletions:
        _delete_local_files(syncer, deletions)
        _record_synced(state, syncer, {item.entity_id: None for item in deletions})
    return errors


async def _push_selected(
    syncer: BaseSyncer,
    items: list[ThreeWayDiffItem],
    local: dict[str, dict[str, Any]],
    remote: dict[str, dict[str, Any]],
    state: SyncState | None,
    sync_deletions: bool,
) -> int:
    """Push these three-way items (and only these), record them; returns the
    error count. Deletions only go with `sync_deletions`."""
    if isinstance(syncer, DashboardSyncer):
        try:
            push_items = _dashboard_push_items(syncer, items, local, remote)
        except ViewKeyCollision as e:
            console.print(f"  [red]Error[/red] views collide ({e})")
            return 1
        if not push_items:
            return 0
        result = await syncer.push(
            sync_deletions=sync_deletions, dry_run=False, diff_items=push_items
        )
        plan = PushPlan(syncer, actions=push_items, local=local, units=_dashboard_units(items))
        _record_push(plan, result, state)
        return _report_errors(result)

    push_items = _three_way_to_diff_items(items, direction="push")
    if not sync_deletions:
        push_items = [item for item in push_items if item.status != "deleted"]
    if not push_items:
        return 0
    result = await syncer.push(sync_deletions=sync_deletions, dry_run=False, diff_items=push_items)
    _record_push(PushPlan(syncer, actions=push_items, local=local), result, state)
    return _report_errors(result)


type RenameInclude = Callable[[Path], bool] | None
type RenamePlan = tuple[BaseSyncer, RenameInclude, list[tuple[Path, Path]]]


def _path_matches(
    file_path: str | None,
    file_filters: list[Path],
    targets: dict[str, str] | None = None,
) -> bool:
    """Whether a path filter names this file, as it is or as it will be named.

    `targets` maps a file the rename pass will move to where it goes, so a
    filter can name a helper by either file: before the first rename pass,
    `pull helpers/template/sensor/douwe_where.yaml` must still find the
    `douwe.yaml` it is about to become.
    """
    if not file_path:
        return False
    candidates = [file_path]
    if targets and file_path in targets:
        candidates.append(targets[file_path])
    return any(_matches_filter(c, f) for c in candidates for f in file_filters)


def _filter_diff_items(
    items: list[DiffItem], file_filters: list[Path], targets: dict[str, str] | None = None
) -> list[DiffItem]:
    return [item for item in items if _path_matches(item.file_path, file_filters, targets)]


def _plan_renames(
    syncer: BaseSyncer, file_filters: list[Path] | None
) -> tuple[dict[str, str], RenamePlan | None]:
    """Config entry helper files that aren't named after their own `id` yet.

    Pull and sync only rewrite what changed in HA, so a file named the old way
    (or after an `id` changed locally) would stay put until its helper changes.
    This finds them all, from the local files alone, so a repo converges in
    one go. With path filters, only the files they match move, by their name
    now or the name they're moving to.

    Returns the moves of every file (current path -> new, both relative; what
    filters are matched against, see `_path_matches`) and the plan for the
    files the filters select, or None if none of them moves.
    """
    from ha_sync.sync.base import ConfigEntryBasedSyncer
    from ha_sync.sync.config_entries import ConfigEntrySyncer
    from ha_sync.utils import relative_path

    if not isinstance(syncer, ConfigEntrySyncer | ConfigEntryBasedSyncer):
        return {}, None
    targets = {
        relative_path(old): relative_path(new)
        for old, new in syncer.rename_files_to_ids(dry_run=True)
    }
    include: RenameInclude = None
    if file_filters:
        filters = file_filters

        def selected(path: Path) -> bool:
            return _path_matches(relative_path(path), filters, targets)

        include = selected

    moves = syncer.rename_files_to_ids(dry_run=True, include=include)
    return targets, ((syncer, include, moves) if moves else None)


def _moved_paths(plans: list[RenamePlan]) -> dict[str, str]:
    """What the rename plans will move: current relative path -> new one."""
    from ha_sync.utils import relative_path

    return {relative_path(old): relative_path(new) for _, _, moves in plans for old, new in moves}


def _display_path(file_path: str | None, fallback: str, moved: dict[str, str] | None) -> str:
    """A file's path in a preview: `old -> new` when the rename pass moves it
    first, since that's where the write lands."""
    if file_path and moved and file_path in moved:
        return f"{file_path} -> {moved[file_path]}"
    return file_path or fallback


def _print_rename_plans(plans: list[RenamePlan]) -> None:
    from ha_sync.utils import relative_path

    if not plans:
        return
    console.print("[bold]Local files to rename after their entity id:[/bold]\n")
    for _, _, renames in plans:
        for old, new in renames:
            console.print(f"  [blue]R[/blue] {relative_path(old)} -> {relative_path(new)}")
    console.print()


def _rename_file_states(plans: list[RenamePlan]) -> dict[str, float]:
    """mtimes of the files the plans move, for the staleness check."""
    return {
        str(old): old.stat().st_mtime for _, _, moves in plans for old, _ in moves if old.exists()
    }


def _apply_rename_plans(plans: list[RenamePlan]) -> bool:
    """Carry out the rename plans. Reports failures, never raises; False if any.

    A failed move leaves that file where it was (or names the temporary file it
    is in), and the moves that did happen are listed as usual.
    """
    from ha_sync.sync.base import ConfigEntryBasedSyncer
    from ha_sync.sync.config_entries import ConfigEntrySyncer
    from ha_sync.sync.helper_files import PlacementError
    from ha_sync.utils import relative_path

    ok = True
    for syncer, include, _ in plans:
        assert isinstance(syncer, ConfigEntrySyncer | ConfigEntryBasedSyncer)
        console.print(f"\n[bold]Renaming {syncer.entity_type} files...[/bold]")
        failed: list[str] = []
        error: Exception | None = None
        try:
            moves = syncer.rename_files_to_ids(include=include)
        except PlacementError as e:
            moves = [(p.old, p.new) for p in e.done if p.action == "renamed" and p.old]
            failed = [relative_path(p.old or p.new) for p in e.failed]
            error = e
        except Exception as e:  # e.g. a file that no longer parses
            moves = []
            error = e
        for old, new in moves:
            console.print(f"  [blue]Renamed[/blue] {relative_path(old)} -> {relative_path(new)}")
        if error is not None:
            ok = False
            console.print(f"  [red]Error[/red] renaming {syncer.entity_type} files: {error}")
            for note in getattr(error, "__notes__", []):
                console.print(f"    [red]{note}[/red]")
            for path in failed:
                console.print(f"    [red]Not moved[/red] {path}")
    return ok


def _pull_items(items: list[DiffItem], sync_deletions: bool) -> list[DiffItem]:
    """A two-way diff's items, as what a pull would do with each."""
    pull_items: list[DiffItem] = []
    for item in items:
        if item.status == "deleted":
            # Remote has it, local doesn't -> will create locally
            pull_items.append(
                DiffItem(
                    entity_id=item.entity_id,
                    status="added",  # Flip: it's an "add" from pull perspective
                    entity_type=item.entity_type,
                    local=item.local,
                    remote=item.remote,
                    file_path=item.file_path,
                )
            )
        elif item.status == "modified":
            pull_items.append(item)
        elif item.status == "added" and sync_deletions:
            # Local has it, remote doesn't -> will delete locally if sync_deletions
            pull_items.append(
                DiffItem(
                    entity_id=item.entity_id,
                    status="deleted",  # Flip: it's a "delete" from pull perspective
                    entity_type=item.entity_type,
                    local=item.local,
                    remote=item.remote,
                    file_path=item.file_path,
                )
            )
    return pull_items


def _orphan_count(
    syncer: BaseSyncer,
    local: dict[str, dict[str, Any]],
    remote: dict[str, dict[str, Any]],
    file_filters: list[Path] | None,
    targets: dict[str, str],
    exclude: set[str] | None = None,
) -> int:
    """Local files HA doesn't have, within the paths being pulled.

    `exclude`: ones about to be deleted (gone from HA since the last commit).
    """
    fp_fn = _get_file_path_fn(syncer, local, remote)
    return sum(
        1
        for entity_id in local
        if entity_id not in remote
        and syncer.was_read(entity_id)
        and entity_id not in (exclude or set())
        and (
            not file_filters
            or _path_matches(fp_fn(entity_id) if fp_fn else None, file_filters, targets)
        )
    )


def _print_orphans(syncer: BaseSyncer, count: int) -> None:
    if count:
        noun = "dashboard(s)" if isinstance(syncer, DashboardSyncer) else "file(s)"
        console.print(
            f"  [dim]{count} local {noun} not in HA (use --sync-deletions to remove)[/dim]"
        )


async def _pull_two_way(
    config: SyncConfig,
    paths: list[str] | None,
    sync_deletions: bool,
    dry_run: bool = False,
    yes: bool = False,
) -> None:
    """Two-way pull (outside git): preview local vs HA, confirm, then write."""
    if dry_run:
        console.print("[cyan]Dry run mode - no changes will be made[/cyan]\n")

    console.print("[bold]Fetching changes from Home Assistant...[/bold]\n")

    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        pulls: list[
            tuple[BaseSyncer, list[Path] | None, list[DiffItem], dict[str, dict], dict[str, str]]
        ] = []
        rename_plans: list[RenamePlan] = []
        for syncer, file_filters in syncers_with_filters:
            targets, plan = _plan_renames(syncer, file_filters)
            if plan:
                rename_plans.append(plan)
            remote = await syncer.get_remote_entities()
            items = _pull_items(
                _read_items(syncer, await syncer.diff(remote=remote)), sync_deletions
            )
            if file_filters:
                items = _filter_diff_items(items, file_filters, targets)
            pulls.append((syncer, file_filters, items, remote, targets))

        all_items = [item for _, _, items, _, _ in pulls for item in items]
        if not all_items and not rename_plans:
            console.print("[dim]No changes to pull[/dim]")
            return

        _print_rename_plans(rename_plans)
        if all_items:
            _display_diff_items(all_items, direction="pull", moved=_moved_paths(rename_plans))

        if dry_run:
            return

        if not yes:
            _confirm_or_abort("pull these changes")

        # Files move to their ids first, so what is pulled next lands in the
        # right file and nothing else moves.
        renamed_ok = _apply_rename_plans(rename_plans)
        errors = 0

        for syncer, file_filters, items, remote, targets in pulls:
            if not items:
                continue
            console.print(f"\n[bold]Pulling {syncer.entity_type}s...[/bold]")
            if file_filters is None:
                result = await syncer.pull(sync_deletions=sync_deletions, remote=remote)
            else:
                # Only what the filters selected (and the preview showed).
                subset = {
                    item.entity_id: remote[item.entity_id]
                    for item in items
                    if item.status != "deleted" and item.entity_id in remote
                }
                result = await syncer.pull(remote=subset, report_orphans=False)
                deletions = [item for item in items if item.status == "deleted"]
                if deletions:
                    _delete_local_files(syncer, deletions)
                if not sync_deletions:
                    local = syncer.get_local_entities()
                    _print_orphans(
                        syncer, _orphan_count(syncer, local, remote, file_filters, targets)
                    )

            errors += _report_errors(result)
            if not result.has_errors and result.has_changes:
                total = len(result.created) + len(result.updated) + len(result.deleted)
                console.print(f"  [green]Synced {total} entities[/green]")

        _exit_on_failure(renamed_ok, errors)


@app.command()
def push(
    paths: Annotated[
        list[str] | None,
        typer.Argument(help="Paths to push (e.g., automations/, helpers/template/)"),
    ] = None,
    all_items: Annotated[
        bool,
        typer.Option("--all", "-a", help="Push all local items, not just changed ones"),
    ] = False,
    sync_deletions: Annotated[
        bool,
        typer.Option("--sync-deletions", help="Delete remote entities not in local files"),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be done without making changes"),
    ] = False,
    ours: Annotated[
        bool,
        typer.Option(
            "--ours",
            help="Also push what changed in HA since it was last synced (conflicts included), "
            "overwriting HA's version with the local files",
        ),
    ] = False,
) -> None:
    """Push local changes to Home Assistant.

    In a git repo, only what changed locally since it was last synced is
    pushed (the base is what ha-sync recorded then, in .git/ha-sync/, else
    HEAD; as sync and pull do): what was changed in HA since then is listed
    and left alone (run sync to pull it, or pass --ours), so a push never
    reverts an edit made in HA's UI. Shows a preview and asks for
    confirmation; exactly what the preview lists is pushed. Exits 1 if
    anything failed, 2 if not confirmed, 3 if something was held back.
    """
    with logfire.span(
        "ha-sync push", paths=paths, all=all_items, dry_run=dry_run, yes=yes, ours=ours
    ):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        asyncio.run(
            _push(
                config,
                paths,
                all_items=all_items,
                sync_deletions=sync_deletions,
                dry_run=dry_run,
                yes=yes,
                ours=ours,
            )
        )


@dataclass
class PushPlan:
    """What push does with one syncer, decided once and shown before it happens."""

    syncer: BaseSyncer
    # Handed to `syncer.push` as they are: never None, so it never re-diffs.
    actions: list[DiffItem] = field(default_factory=lambda: list[DiffItem]())
    # The preview's lines: the actions, except a dashboard's, shown per view.
    shown: list[DiffItem] = field(default_factory=lambda: list[DiffItem]())
    # Changed in HA since ha-sync last synced it: not pushed, unless --ours.
    changed_in_ha: list[DiffItem] = field(default_factory=lambda: list[DiffItem]())
    # Changed on both sides: not pushed, unless --ours.
    conflicts: list[DiffItem] = field(default_factory=lambda: list[DiffItem]())
    # Back at HEAD's version while HA has what was last pushed: pushing would
    # revert HA. Not pushed, unless --ours.
    reverting: list[DiffItem] = field(default_factory=lambda: list[DiffItem]())
    # Deleted locally: not pushed without --sync-deletions.
    deleted_locally: list[DiffItem] = field(default_factory=lambda: list[DiffItem]())
    # Files push renames (automations follow their alias): current -> new.
    moved: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    # Not pushed because it can't be done safely: name -> why.
    refused: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    # The local entities, as planned from (what is recorded once pushed).
    local: dict[str, dict[str, Any]] = field(default_factory=lambda: dict[str, dict[str, Any]]())
    # Dashboards: the units each pushed dashboard takes from the local files.
    units: dict[str, set[str]] = field(default_factory=lambda: dict[str, set[str]]())


async def _plan_push(
    syncer: BaseSyncer,
    file_filters: list[Path] | None,
    targets: dict[str, str],
    *,
    state: SyncState | None,
    three_way: bool,
    all_items: bool,
    ours: bool,
    sync_deletions: bool,
) -> PushPlan:
    """Decide what pushing this syncer's (filtered) files does.

    Three-way: an entity changed locally since ha-sync last synced it (or
    since HEAD, for one it never has; see ha_sync.state) is pushed; one HA
    changed since then is held back, as is a conflict, unless `ours`.
    Two-way (no git history) the base is HA itself, so every local difference
    counts as a local change.

    What to send comes from the syncer's own two-way diff (renames included),
    so `syncer.push` gets the items it understands; the three-way diff only
    decides which of them go.
    """
    remote = await syncer.get_remote_entities()
    local = syncer.get_local_entities()
    head = syncer.get_base_entities() if three_way else remote

    if isinstance(syncer, DashboardSyncer):
        return await _plan_dashboard_push(
            syncer,
            file_filters,
            head,
            local,
            remote,
            state=state if three_way else None,
            all_items=all_items,
            ours=ours,
            sync_deletions=sync_deletions,
        )

    tw_result, _ = _compute_syncer_three_way(
        syncer, head, local, remote, state if three_way else None
    )
    where: dict[str, str] = {}
    for item in tw_result.local_only:
        where[item.entity_id] = "reverts" if item.reverts else "local"
    for item in tw_result.remote_only:
        where[item.entity_id] = "remote"
    for item in tw_result.conflicts:
        where[item.entity_id] = "both"

    two_way = await syncer.diff(remote=remote)

    if isinstance(syncer, AutomationSyncer):
        # A file whose `id` changed is one automation renamed, not one
        # deleted (left running without --sync-deletions) and one created.
        # What each file held before: HEAD's, and what ha-sync last pushed.
        before = dict(head)
        if state is not None and three_way:
            for old, value in state.recorded(syncer).items():
                if isinstance(value, dict) and value.get("_filename") and old not in before:
                    before[old] = value
        id_changes = {
            old: new
            for old, new in syncer.id_changes(before, local).items()
            if old in remote and new not in remote
        }
        if id_changes:
            fp_fn = _get_file_path_fn(syncer, local, remote)
            renamed = set(id_changes) | set(id_changes.values())
            two_way = [item for item in two_way if item.entity_id not in renamed]
            two_way += [
                DiffItem(
                    entity_id=old,
                    status="renamed",
                    entity_type=syncer.entity_type,
                    local=local[new],
                    remote=remote[old],
                    new_id=new,
                    file_path=fp_fn(new) if fp_fn else None,
                )
                for old, new in id_changes.items()
            ]

    if file_filters:
        two_way = _filter_diff_items(two_way, file_filters, targets)

    plan = PushPlan(syncer, local=local)
    for item in two_way:
        ids = [item.entity_id] + ([item.new_id] if item.status == "renamed" and item.new_id else [])
        sides = {where[i] for i in ids if i in where}
        # The new id committed but never pushed reads as gone from HA, which
        # never had it: the rename is the local change.
        if (
            item.status == "renamed"
            and item.new_id
            and where.get(item.new_id) == "remote"
            and not (state and item.new_id in state.recorded(syncer))
        ):
            sides = {where[item.entity_id]} if item.entity_id in where else {"local"}

        if item.status == "deleted" and not sync_deletions:
            # HA has it, the files don't. Listed when the file was deleted since
            # it was last synced; an entity that is new in HA isn't a local change.
            if sides == {"local"}:
                plan.deleted_locally.append(item)
            continue

        if all_items or (ours and sides):
            plan.actions.append(item)
        elif "remote" in sides:
            plan.changed_in_ha.append(item)
        elif "both" in sides:
            plan.conflicts.append(item)
        elif "reverts" in sides:
            plan.reverting.append(item)
        elif "local" in sides:
            plan.actions.append(item)
        # else: unchanged on both sides since last synced; the two-way
        # difference is only how each side is written.

    if all_items:
        # --all pushes the unchanged ones too.
        listed = {i for item in two_way for i in (item.entity_id, item.new_id) if i}
        fp_fn = _get_file_path_fn(syncer, local, remote)
        for entity_id in local:
            if entity_id in listed or entity_id not in remote:
                continue
            file_path = fp_fn(entity_id) if fp_fn else None
            if file_filters and not _path_matches(file_path, file_filters, targets):
                continue
            plan.actions.append(
                DiffItem(
                    entity_id=entity_id,
                    status="modified",
                    entity_type=syncer.entity_type,
                    file_path=file_path,
                )
            )

    plan.shown = list(plan.actions)

    if isinstance(syncer, AutomationSyncer):
        from ha_sync.utils import relative_path

        for item in plan.actions:
            if item.status in ("added", "modified") and item.entity_id in local:
                move = syncer.alias_rename(item.entity_id, local[item.entity_id])
                if move:
                    plan.moved[relative_path(move[0])] = relative_path(move[1])
    return plan


async def _plan_dashboard_push(
    syncer: DashboardSyncer,
    file_filters: list[Path] | None,
    head: dict[str, dict[str, Any]],
    local: dict[str, dict[str, Any]],
    remote: dict[str, dict[str, Any]],
    *,
    state: SyncState | None,
    all_items: bool,
    ours: bool,
    sync_deletions: bool,
) -> PushPlan:
    """A dashboard push, decided per view.

    HA saves a dashboard whole, so what is sent is HA's dashboard with only
    the pushed views (and `_meta`, and the view order) replaced by the local
    ones: a view filter, or a view changed in HA, never has the other views
    overwritten. A dashboard whose views can't be told apart is refused.
    """
    from ha_sync.utils import relative_path

    plan = PushPlan(syncer, local=local)
    two_way = await syncer.diff(remote=remote)
    if file_filters:
        two_way = _filter_diff_items(two_way, file_filters)

    # Whole dashboards: url_path renames and dashboards gone locally.
    whole: set[str] = set()
    for item in two_way:
        if item.status == "renamed":
            whole.add(item.entity_id)
            plan.actions.append(item)
        elif item.status == "deleted":
            whole.add(item.entity_id)
            if sync_deletions:
                plan.actions.append(item)
            elif item.entity_id in head:
                plan.deleted_locally.append(item)

    if all_items:
        for item in two_way:
            if item.entity_id not in whole and item.status in ("added", "modified"):
                whole.add(item.entity_id)
        for dir_name in local:
            dir_path = relative_path(syncer.local_path / dir_name)
            if dir_name in whole or dir_name not in remote:
                continue
            if file_filters and not any(_matches_filter(dir_path, f) for f in file_filters):
                continue
            whole.add(dir_name)
        for dir_name in sorted(whole - {i.entity_id for i in plan.actions}):
            if dir_name not in local:
                continue
            plan.actions.append(
                DiffItem(
                    entity_id=dir_name,
                    status="modified" if dir_name in remote else "added",
                    entity_type=syncer.entity_type,
                    file_path=relative_path(syncer.local_path / dir_name),
                    update_meta=True,
                )
            )
        plan.shown = list(plan.actions)
        return plan

    tw_result, _ = _compute_syncer_three_way(syncer, head, local, remote, state)
    for dir_name, why in tw_result.refused.items():
        dir_path = relative_path(syncer.local_path / dir_name)
        if not file_filters or any(
            _matches_filter(dir_path, f) or Path(dir_path) in f.parents for f in file_filters
        ):
            plan.refused[dir_path] = why

    def selected(items: list[ThreeWayDiffItem]) -> list[ThreeWayDiffItem]:
        items = [i for i in items if i.entity_id not in whole and i.entity_id in local]
        if file_filters:
            items = _filter_three_way_items(items, file_filters)
        return items

    pushed = [i for i in selected(tw_result.local_only) if not i.reverts]
    held_back = [i for i in selected(tw_result.local_only) if i.reverts]
    held_remote = selected(tw_result.remote_only)
    held_both = selected(tw_result.conflicts)
    if ours:
        pushed += held_back + held_remote + held_both
        held_back, held_remote, held_both = [], [], []

    plan.shown += [i for i in plan.actions]
    plan.shown += [_view_item(i) for i in pushed]
    plan.changed_in_ha = [_view_item(i) for i in held_remote]
    plan.conflicts = [_view_item(i) for i in held_both]
    plan.reverting = [_view_item(i) for i in held_back]

    plan.units = _dashboard_units(pushed)
    for dir_name, keys in sorted(plan.units.items()):
        plan.actions.append(
            DiffItem(
                entity_id=dir_name,
                status="modified" if dir_name in remote else "added",
                entity_type=syncer.entity_type,
                file_path=relative_path(syncer.local_path / dir_name),
                push_data=syncer.merge_views(remote.get(dir_name), local[dir_name], keys),
                update_meta=META_UNIT in keys,
            )
        )
    return plan


def _view_item(item: ThreeWayDiffItem) -> DiffItem:
    """A dashboard view's three-way item, as a push preview line (HA -> local)."""
    if item.local is None:
        status = "deleted"
    elif item.remote is None:
        status = "added"
    else:
        status = "modified"
    file_path = item.file_path
    if item.unit == ORDER_UNIT and file_path:
        file_path = f"{file_path} (view order)"
    return DiffItem(
        entity_id=item.entity_id,
        status=status,
        entity_type=item.entity_type,
        local=item.local,
        remote=item.remote,
        file_path=file_path,
    )


def _print_held(items: list[DiffItem], heading: str, hint: str) -> None:
    """List what push leaves alone, and why."""
    if not items:
        return
    console.print(f"[bold yellow]{heading}[/bold yellow]")
    console.print(f"[dim]{hint}[/dim]\n")
    for item in sorted(items, key=lambda x: x.file_path or x.entity_id):
        console.print(f"  [yellow]{item.status}[/yellow] {item.file_path or item.entity_id}")
        if item.status == "modified" and item.local and item.remote:
            _print_yaml_diff(item.remote, item.local, "HA", "local file")
    console.print()


def _record_push(plan: PushPlan, result: SyncResult, state: SyncState | None) -> None:
    """After a push: what HA now has, for each entity it took."""
    if state is None:
        return
    syncer = plan.syncer
    if isinstance(syncer, DashboardSyncer):
        failed = {d for d, _ in result.errors}
        for item in plan.actions:
            if item.entity_id in failed:
                continue
            if item.status == "deleted":
                state.forget_dashboard(syncer, item.entity_id)
            elif item.entity_id in plan.units:
                _record_dashboard_units(
                    state,
                    syncer,
                    item.entity_id,
                    plan.local.get(item.entity_id),
                    plan.units[item.entity_id],
                    by_position=True,
                )
        return

    from ha_sync.sync.base import ConfigEntryBasedSyncer
    from ha_sync.sync.config_entries import ConfigEntrySyncer

    # A created config entry gets its id from HA; the next pull names it.
    new_ids_from_ha = isinstance(syncer, ConfigEntrySyncer | ConfigEntryBasedSyncer)
    synced: dict[str, dict[str, Any] | None] = {}
    for item in plan.actions:
        if item.status == "renamed" and item.new_id:
            if item.new_id in plan.local and item.entity_id not in {e for e, _ in result.errors}:
                synced[item.entity_id] = None
                synced[item.new_id] = plan.local[item.new_id]
        elif item.status == "deleted":
            synced[item.entity_id] = None
        elif item.entity_id in plan.local and not (item.status == "added" and new_ids_from_ha):
            synced[item.entity_id] = plan.local[item.entity_id]
    _record_synced(state, syncer, synced, result)


REVERT_HINT = (
    "Your file matches the committed version, which differs from what ha-sync last pushed "
    "(and HA still has): ha-sync can't tell whether that's a revert (checkout, stash, reset) "
    "or a rewritten commit (amend, rebase, squash). `ha-sync sync --theirs` puts HA's "
    "version in your file; `push --ours` pushes your file over it."
)

# Exit code when the paths named something push held back (changed in HA,
# or on both sides): nothing failed, but not everything asked for was done.
EXIT_HELD_BACK = 3


async def _push(
    config: SyncConfig,
    paths: list[str] | None,
    *,
    all_items: bool = False,
    sync_deletions: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    ours: bool = False,
) -> None:
    """Preview, confirm and push, all from one plan.

    Each syncer is handed exactly the items its preview listed (an empty
    syncer isn't called at all), so the push can't do more than was shown.
    """
    if dry_run:
        console.print("[cyan]Dry run mode - no changes will be made[/cyan]\n")

    three_way = is_git_repo() and git_has_commits()
    if not three_way:
        console.print(
            "[yellow]Not in a git repo with commits: comparing local files with HA only, "
            "so anything changed in HA's UI since your last pull will be overwritten.[/yellow]\n"
        )
    state = SyncState.for_checkout(config.url) if three_way else None

    console.print("[bold]Comparing local files with Home Assistant...[/bold]\n")

    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        plans: list[PushPlan] = []
        rename_plans: list[RenamePlan] = []
        for syncer, file_filters in syncers_with_filters:
            targets, rename_plan = _plan_renames(syncer, file_filters)
            if rename_plan:
                rename_plans.append(rename_plan)
            plans.append(
                await _plan_push(
                    syncer,
                    file_filters,
                    targets,
                    state=state,
                    three_way=three_way,
                    all_items=all_items,
                    ours=ours,
                    sync_deletions=sync_deletions,
                )
            )

        shown = [item for plan in plans for item in plan.shown]
        held = [
            item for plan in plans for item in plan.changed_in_ha + plan.conflicts + plan.reverting
        ]
        refused = {name: why for plan in plans for name, why in plan.refused.items()}
        moved = _moved_paths(rename_plans)
        for plan in plans:
            moved.update(plan.moved)

        # Show preview. Config entry helper files move to their ids first, like
        # pull and sync do, so nothing moves without being listed here.
        for name, why in refused.items():
            console.print(f"[red]Not pushing {name}:[/red] {why}\n")
        _print_rename_plans(rename_plans)
        _print_held(
            [item for plan in plans for item in plan.changed_in_ha],
            "Changed in HA since ha-sync last synced it (not pushed):",
            "See what changed with `ha-sync diff`. `ha-sync sync` takes HA's version "
            "(replacing your file); `push --ours` overwrites HA's with your file.",
        )
        _print_held(
            [item for plan in plans for item in plan.conflicts],
            "Changed both in your files and in HA (not pushed):",
            "Compare with `ha-sync diff`. `push --ours` overwrites HA's version with your file; "
            "`sync --theirs` replaces your file with HA's.",
        )
        _print_held(
            [item for plan in plans for item in plan.reverting],
            "Back at the committed version, not what ha-sync last pushed (not pushed):",
            REVERT_HINT,
        )
        _print_held(
            [item for plan in plans for item in plan.deleted_locally],
            "Deleted locally (not pushed without --sync-deletions):",
            "HA keeps these until you push with --sync-deletions.",
        )

        def finish(errors: int = 0, renamed_ok: bool = True) -> None:
            if state is not None:
                state.save()
            _exit_on_failure(renamed_ok, errors + len(refused))
            if held:
                console.print(f"\n[yellow]{len(held)} change(s) held back; see above.[/yellow]")
                raise typer.Exit(EXIT_HELD_BACK)

        if not shown and not rename_plans:
            if not held and not refused:
                console.print("[dim]No changes to push[/dim]")
            finish()
            return

        if shown:
            console.print("[bold]Will be pushed:[/bold]\n")
            _display_diff_items(shown, direction="push", moved=moved)
            if any(isinstance(p.syncer, DashboardSyncer) and p.units for p in plans):
                console.print(
                    "[dim]Dashboards are saved whole: each one listed is sent as HA has it "
                    "with only the views above replaced.[/dim]\n"
                )

        if dry_run:
            for plan in plans:
                if plan.actions:
                    console.print(f"\n[bold]Would push {plan.syncer.entity_type}s:[/bold]")
                    await plan.syncer.push(
                        sync_deletions=sync_deletions, dry_run=True, diff_items=plan.actions
                    )
            finish()
            return

        # Record file states for staleness detection
        file_states = {**_record_file_states(shown), **_rename_file_states(rename_plans)}

        if not yes:
            _confirm_or_abort("push these changes")

        # Check for staleness before executing push
        stale_files = _check_file_staleness(file_states)
        if stale_files:
            console.print("\n[red]Error: Files changed since diff was computed![/red]")
            console.print("Changed files:")
            for file_path in stale_files:
                console.print(f"  - {file_path}")
            console.print("\n[dim]Re-run the command to see the updated diff.[/dim]")
            raise typer.Exit(1)

        renamed_ok = _apply_rename_plans(rename_plans)

        errors = 0
        for plan in plans:
            if not plan.actions:
                continue
            console.print(f"\n[bold]Pushing {plan.syncer.entity_type}s...[/bold]")
            result = await plan.syncer.push(
                sync_deletions=sync_deletions, dry_run=False, diff_items=plan.actions
            )
            _record_push(plan, result, state)
            errors += _report_errors(result)
            if not result.has_errors and result.has_changes:
                total = (
                    len(result.created)
                    + len(result.updated)
                    + len(result.deleted)
                    + len(result.renamed)
                )
                console.print(f"  [green]Synced {total} entities[/green]")

        finish(errors, renamed_ok)


@app.command()
def diff(
    paths: Annotated[
        list[str] | None,
        typer.Argument(help="Paths to diff (e.g., automations/, helpers/template/)"),
    ] = None,
) -> None:
    """Show differences between local and remote."""
    with logfire.span("ha-sync diff", paths=paths):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        asyncio.run(_diff(config, paths))


async def _diff(config: SyncConfig, paths: list[str] | None) -> None:
    """Show differences between local and remote.

    Uses three-way diff when in a git repo (base=last synced or HEAD, local=disk,
    remote=HA).
    Falls back to two-way diff (local vs remote) when not in git.
    """
    in_git = is_git_repo()

    if in_git:
        await _diff_three_way(config, paths)
    else:
        await _diff_two_way(config, paths)


async def _diff_two_way(config: SyncConfig, paths: list[str] | None) -> None:
    """Two-way diff: local vs remote (fallback when not in git)."""
    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)
        all_items: list[tuple[str, DiffItem]] = []

        for syncer, file_filters in syncers_with_filters:
            items = _read_items(syncer, await syncer.diff())
            if file_filters:
                targets, _ = _plan_renames(syncer, file_filters)
                items = _filter_diff_items(items, file_filters, targets)
            for item in items:
                all_items.append((syncer.entity_type, item))

        if not all_items:
            console.print("[dim]No differences[/dim]")
            return

        for _entity_type_name, item in sorted(all_items, key=lambda x: (x[1].status, x[0])):
            _print_diff_item(item)


async def _diff_three_way(config: SyncConfig, paths: list[str] | None) -> None:
    """Three-way diff: base (HEAD) vs local (disk) vs remote (HA)."""
    state = SyncState.for_checkout(config.url)
    results: list[ThreeWayDiffResult] = []

    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        all_local: list[ThreeWayDiffItem] = []
        all_remote: list[ThreeWayDiffItem] = []
        all_conflicts: list[ThreeWayDiffItem] = []

        for syncer, file_filters in syncers_with_filters:
            base = syncer.get_base_entities()
            local = syncer.get_local_entities()
            remote = await syncer.get_remote_entities()

            tw_result, _merged = _compute_syncer_three_way(syncer, base, local, remote, state)
            results.append(tw_result)

            if file_filters:
                targets, _ = _plan_renames(syncer, file_filters)
                tw_result = _filter_three_way_result(tw_result, file_filters, targets)

            all_local.extend(tw_result.local_only)
            all_remote.extend(tw_result.remote_only)
            all_conflicts.extend(tw_result.conflicts)

        _print_refused(results)
        if not all_local and not all_remote and not all_conflicts:
            console.print("[dim]No differences[/dim]")
            return

        if all_local:
            console.print("[bold]Local changes[/bold] (not yet in HA):\n")
            for item in all_local:
                _print_three_way_item(item, side="local")
            console.print()

        if all_remote:
            console.print("[bold]Remote changes[/bold] (not yet pulled):\n")
            for item in all_remote:
                _print_three_way_item(item, side="remote")
            console.print()

        if all_conflicts:
            console.print("[bold red]Conflicts[/bold red] (changed on both sides):\n")
            for item in all_conflicts:
                _print_three_way_item(item, side="both")
            console.print()


def _get_normalize_fn(
    syncer: BaseSyncer,
) -> Callable[[str, dict[str, Any]], dict[str, Any]] | None:
    """Get a normalize function for a syncer, if available.

    Returns a function with signature (entity_id, data) -> normalized_data.
    The entity_id is used to inject missing 'id' fields (e.g., HA's script
    and scene config APIs omit the id from the response body).
    """
    from ha_sync.sync.automations import AutomationSyncer
    from ha_sync.sync.base import ConfigEntryBasedSyncer, SimpleEntitySyncer
    from ha_sync.sync.config_entries import ConfigEntrySyncer
    from ha_sync.sync.dashboards import DashboardSyncer

    if isinstance(syncer, AutomationSyncer):
        from ha_sync.models import Automation

        def norm_auto(entity_id: str, data: dict[str, Any]) -> dict[str, Any]:
            clean = {k: v for k, v in data.items() if not k.startswith("_")}
            if "id" not in clean:
                clean = {"id": entity_id, **clean}
            return Automation.normalize(clean)

        return norm_auto
    elif isinstance(syncer, SimpleEntitySyncer):

        def norm_simple(entity_id: str, data: dict[str, Any]) -> dict[str, Any]:
            clean = {k: v for k, v in data.items() if not k.startswith("_")}
            if "id" not in clean:
                clean = {"id": entity_id, **clean}
            return syncer.normalize(clean)

        return norm_simple
    elif isinstance(syncer, ConfigEntryBasedSyncer):

        def norm_config_entry_based(entity_id: str, data: dict[str, Any]) -> dict[str, Any]:
            clean = {k: v for k, v in data.items() if k not in ("_filename", "subtype")}
            subtype = data.get("subtype")
            if subtype:
                model_class = syncer._get_model_for_subtype(subtype)
                if model_class:
                    try:
                        return model_class.normalize(clean)
                    except Exception:
                        pass
            return clean

        return norm_config_entry_based
    elif isinstance(syncer, ConfigEntrySyncer):

        def norm_config_entry(entity_id: str, data: dict[str, Any]) -> dict[str, Any]:
            clean = {k: v for k, v in data.items() if k != "_filename"}
            return syncer._normalize(clean)

        return norm_config_entry
    elif isinstance(syncer, DashboardSyncer):

        def norm_dashboard(entity_id: str, data: dict[str, Any]) -> dict[str, Any]:
            if "config" in data:
                return {"config": syncer._normalize_config(data["config"])}
            return data

        return norm_dashboard
    elif isinstance(syncer, HelperSyncer):
        from ha_sync.models import HELPER_MODELS

        # Through the same model pull writes with and compares by, so the
        # defaults HA fills in (input_text's `min: 0` / `mode: text`, a
        # counter's `maximum: null`) aren't a change: pull would write
        # nothing for them, and sync would list them again every time.
        def norm_helper(entity_id: str, data: dict[str, Any]) -> dict[str, Any]:
            helper_type = data.get("type") or entity_id.split("/")[0]
            clean = {k: v for k, v in data.items() if k != "type"}
            if "id" not in clean:
                clean = {"id": entity_id.split("/")[-1], **clean}
            model_class = HELPER_MODELS.get(helper_type)
            if model_class is None:
                return clean
            try:
                return model_class.normalize(clean)
            except Exception:
                return clean

        return norm_helper
    return None


def _get_file_path_fn(
    syncer: BaseSyncer,
    local: dict[str, dict[str, Any]] | None = None,
    remote: dict[str, dict[str, Any]] | None = None,
) -> Callable[[str], str | None] | None:
    """Get a file_path function for a syncer.

    Mirrors how the syncer actually names files on write: prefer an existing
    local file's name, otherwise derive it from the entity's config via
    ``get_filename`` (so e.g. scenes show as ``good_morning.yaml``, not their
    opaque numeric id). Falls back to ``<id>.yaml`` when no config is available.
    """
    from ha_sync.sync.base import ConfigEntryBasedSyncer, SimpleEntitySyncer
    from ha_sync.sync.config_entries import ConfigEntrySyncer
    from ha_sync.sync.dashboards import DashboardSyncer
    from ha_sync.sync.helper_files import NAMED_BY_DISPLAY_NAME, helper_filename
    from ha_sync.utils import filename_from_id
    from ha_sync.utils import relative_path as rel_path

    def fp(entity_id: str) -> str | None:
        # Dashboards are stored as a directory of view files, not a single file.
        # Return the directory path (no .yaml suffix) so that filtering by an
        # individual view file (e.g. dashboards/welcome/00_oasis.yaml) still matches
        # the dashboard-level diff item. Otherwise a per-view pull/diff silently drops
        # dashboard conflicts and reports "No changes" while remote edits exist.
        if isinstance(syncer, DashboardSyncer):
            return rel_path(syncer.local_path / entity_id)
        # Subtype-based helpers (templates, groups) live in a subtype subdirectory
        # (e.g. helpers/template/binary_sensor/foo.yaml) and use "subtype/entry_id"
        # entity ids. Joining the bare filename onto local_path would drop the
        # subtype dir, so path filters never match and diff reports "No differences".
        if isinstance(syncer, ConfigEntryBasedSyncer):
            cfg = (local or {}).get(entity_id) or (remote or {}).get(entity_id) or {}
            subtype = cfg.get("subtype") or entity_id.split("/")[0]
            entry_id = cfg.get("entry_id") or entity_id.split("/")[-1]
            filename = cfg.get("_filename") or helper_filename(cfg, entry_id)
            return rel_path(syncer._subtype_path(subtype) / filename)
        local_cfg = (local or {}).get(entity_id)
        if local_cfg and local_cfg.get("_filename"):
            filename = local_cfg["_filename"]
        elif isinstance(syncer, SimpleEntitySyncer):
            config = local_cfg or (remote or {}).get(entity_id) or {}
            filename = syncer.get_filename(entity_id, config)
        elif isinstance(syncer, ConfigEntrySyncer):
            config = local_cfg or (remote or {}).get(entity_id) or {}
            filename = helper_filename(config, entity_id, syncer.domain in NAMED_BY_DISPLAY_NAME)
        else:
            filename = filename_from_id(entity_id)
        return rel_path(syncer.local_path / filename)

    return fp


def _read_items[T: (DiffItem, ThreeWayDiffItem)](syncer: BaseSyncer, items: list[T]) -> list[T]:
    """Only the items about entities the syncer read from HA.

    A read limited to the files a filter names (limit_remote_to_files) leaves
    everything else out of the remote side. Such an entity isn't missing from
    HA, so no item about it means anything: without this, a file the rename
    pass moves into a filtered path reads as deleted in HA, and pull deletes it.
    """
    return [item for item in items if syncer.was_read(item.entity_id)]


def _compute_syncer_three_way(
    syncer: BaseSyncer,
    base: dict[str, dict[str, Any]],
    local: dict[str, dict[str, Any]],
    remote: dict[str, dict[str, Any]],
    state: SyncState | None = None,
) -> tuple[ThreeWayDiffResult, dict[str, dict[str, Any]]]:
    """Compute a three-way diff for a syncer, about the entities it read (see _read_items)."""
    from dataclasses import replace

    result, merged = _compute_syncer_three_way_all(syncer, base, local, remote, state)
    # replace keeps what else the result carries (`refused`).
    return (
        replace(
            result,
            local_only=_read_items(syncer, result.local_only),
            remote_only=_read_items(syncer, result.remote_only),
            conflicts=_read_items(syncer, result.conflicts),
        ),
        merged,
    )


def _compute_syncer_three_way_all(
    syncer: BaseSyncer,
    base: dict[str, dict[str, Any]],
    local: dict[str, dict[str, Any]],
    remote: dict[str, dict[str, Any]],
    state: SyncState | None = None,
) -> tuple[ThreeWayDiffResult, dict[str, dict[str, Any]]]:
    """Compute a three-way diff for a syncer.

    `base` is git HEAD. With `state`, an entity ha-sync has pushed or pulled
    takes what it recorded then as its base instead (see ha_sync.state). A
    local change that only goes back to HEAD's version is marked `reverts`.

    For dashboards, this delegates to per-view three-way diffing so that
    disjoint local/remote view edits auto-merge instead of conflicting. The
    returned second element is a per-dashboard "merged remote" dict (the
    reassembled config to write on pull); for non-dashboard syncers it's the
    plain remote dict, so callers can uniformly pull from it. A dashboard
    whose views can't be told apart is left out and named in `refused`.
    """
    from ha_sync.state import dashboard_unit_key
    from ha_sync.sync.three_way import content_hash

    recorded = state.recorded(syncer) if state else {}

    if isinstance(syncer, DashboardSyncer):
        by_dir: dict[str, dict[str, Any]] = {}
        for key, value in recorded.items():
            dir_name, _, unit = key.partition("\x1f")
            by_dir.setdefault(dir_name, {})[unit] = value
        heads: dict[str, str] = {}
        for dir_name in set(base) | set(local) | set(remote):
            try:
                head_units = syncer._split_into_units(base.get(dir_name), by_position=True)
                units = (
                    set(head_units)
                    | set(syncer._split_into_units(local.get(dir_name), by_position=True))
                    | set(syncer._split_into_units(remote.get(dir_name)))
                )
            except Exception:
                continue  # Colliding views: left out of the diff anyway.
            for unit in units:
                heads[dashboard_unit_key(dir_name, unit)] = content_hash(head_units.get(unit))
        if state is not None:
            state.note_heads(syncer, heads)

        def committed_since(dir_name: str, unit: str) -> bool:
            key = dashboard_unit_key(dir_name, unit)
            return state is not None and state.committed_since(syncer, key, heads.get(key, ""))

        view_diff = syncer.compute_view_three_way(
            base, local, remote, recorded=by_dir, committed_since=committed_since
        )
        result = ThreeWayDiffResult(
            local_only=view_diff.local_only,
            remote_only=view_diff.remote_only,
            conflicts=view_diff.conflicts,
            refused={
                dir_name: f"views with the same identity ({keys}); give each a unique `path`"
                for dir_name, keys in view_diff.collisions.items()
            },
        )
        # Fall back to raw remote for any dashboard without a merged entry.
        merged = {**remote, **view_diff.merged_remote}
        return result, merged

    effective = dict(base)
    for entity_id, value in recorded.items():
        if value is None:
            effective.pop(entity_id, None)
        else:
            effective[entity_id] = value

    norm_fn = _get_normalize_fn(syncer)
    fp_fn = _get_file_path_fn(syncer, local, remote)
    result = compute_three_way_diff(
        effective,
        local,
        remote,
        syncer.entity_type,
        normalize_fn=norm_fn,
        file_path_fn=fp_fn,
    )

    def norm(entity_id: str, data: dict[str, Any] | None) -> dict[str, Any] | None:
        if data is None or norm_fn is None:
            return data
        return norm_fn(entity_id, data)

    if state is None:
        return result, remote
    heads = {
        entity_id: content_hash(norm(entity_id, base.get(entity_id)))
        for entity_id in set(base) | set(local) | set(remote)
    }
    state.note_heads(syncer, heads)
    if not recorded:
        return result, remote

    for item in result.local_only:
        # Back at HEAD's version while HA has the recorded one, and not
        # because of a commit since: a checkout, stash or reset after a push,
        # which pushing would revert in HA.
        entity_id = item.entity_id
        if entity_id in recorded:
            head = norm(entity_id, base.get(entity_id))
            item.reverts = head == norm(
                entity_id, local.get(entity_id)
            ) and not state.committed_since(syncer, entity_id, heads[entity_id])

    if state is not None:
        # A record that says no more than HEAD does (all three agree) is done.
        changed = {i.entity_id for i in result.all_items}
        for entity_id in list(recorded):
            if entity_id in changed:
                continue
            here = norm(entity_id, local.get(entity_id))
            if (
                here
                == norm(entity_id, base.get(entity_id))
                == norm(entity_id, remote.get(entity_id))
            ):
                state.forget(syncer, entity_id)
    return result, remote


def _record_synced(
    state: SyncState | None,
    syncer: BaseSyncer,
    entities: dict[str, dict[str, Any] | None],
    result: SyncResult | None = None,
) -> None:
    """Record what both sides now have for these entities (None: neither).

    Entities `result` reports an error for keep their old record.
    """
    if state is None:
        return
    failed = {entity_id for entity_id, _ in result.errors} if result else set()
    for entity_id, value in entities.items():
        if entity_id not in failed:
            state.record(syncer, entity_id, value)


def _record_dashboard_units(
    state: SyncState | None,
    syncer: DashboardSyncer,
    dir_name: str,
    entity: dict[str, Any] | None,
    units: set[str],
    by_position: bool,
    result: SyncResult | None = None,
) -> None:
    """Record these units of a dashboard as `entity` has them (both sides now do)."""
    from ha_sync.state import dashboard_unit_key

    if state is None or (result and any(d == dir_name for d, _ in result.errors)):
        return
    split = syncer._split_into_units(entity, by_position=by_position)
    for unit in units:
        state.record(syncer, dashboard_unit_key(dir_name, unit), split.get(unit))


def _dashboard_units(items: Sequence[ThreeWayDiffItem]) -> dict[str, set[str]]:
    """Per dashboard, the units these per-view items are about."""
    units: dict[str, set[str]] = {}
    for item in items:
        units.setdefault(item.entity_id, set())
        if item.unit is not None:
            units[item.entity_id].add(item.unit)
    return units


def _print_refused(results: Sequence[ThreeWayDiffResult]) -> int:
    """Name what a diff had to leave out, and how many."""
    refused = [(name, why) for result in results for name, why in result.refused.items()]
    for name, why in refused:
        console.print(f"[red]Skipped {name}:[/red] {why}")
    if refused:
        console.print()
    return len(refused)


def _filter_three_way_items(
    items: list[ThreeWayDiffItem],
    file_filters: list[Path],
    fp_fn: Callable[[str], str | None] | None = None,
    targets: dict[str, str] | None = None,
) -> list[ThreeWayDiffItem]:
    """Filter three-way diff items by file path filters.

    With `targets` (see `_plan_renames`) a filter also matches the file an
    item's file is about to be renamed to.
    """
    filtered = []
    for item in items:
        fp = item.file_path or (fp_fn(item.entity_id) if fp_fn else None)
        if _path_matches(fp, file_filters, targets):
            filtered.append(item)
    return filtered


def _filter_three_way_result(
    result: ThreeWayDiffResult, file_filters: list[Path], targets: dict[str, str] | None = None
) -> ThreeWayDiffResult:
    return ThreeWayDiffResult(
        local_only=_filter_three_way_items(result.local_only, file_filters, targets=targets),
        remote_only=_filter_three_way_items(result.remote_only, file_filters, targets=targets),
        conflicts=_filter_three_way_items(result.conflicts, file_filters, targets=targets),
    )


def _print_three_way_item(
    item: ThreeWayDiffItem, side: str, moved: dict[str, str] | None = None
) -> None:
    """Print a three-way diff item.

    `moved`: files the rename pass moves first (see `_moved_paths`), shown as
    `old -> new` so the preview names the file the write lands in.
    """

    status_colors = {
        "added": "green",
        "modified": "yellow",
        "deleted": "red",
    }

    display_path = _display_path(item.file_path, item.entity_id, moved)

    if side == "local":
        status = item.local_status or "unknown"
        color = status_colors.get(status, "white")
        console.print(f"  [{color}]{status}[/{color}] {display_path}")
        if status == "modified" and item.base and item.local:
            _print_yaml_diff(item.base, item.local, "base", "local")
        elif status == "added" and item.local:
            _print_yaml_content(item.local, "+", "green")
        elif status == "deleted" and item.base:
            _print_yaml_content(item.base, "-", "red")

    elif side == "remote":
        status = item.remote_status or "unknown"
        color = status_colors.get(status, "white")
        console.print(f"  [{color}]{status}[/{color}] {display_path}")
        if status == "modified" and item.base and item.remote:
            _print_yaml_diff(item.base, item.remote, "base", "remote")
        elif status == "added" and item.remote:
            _print_yaml_content(item.remote, "+", "green")
        elif status == "deleted" and item.base:
            _print_yaml_content(item.base, "-", "red")

    elif side == "both":
        console.print(
            f"  [red]conflict[/red] {display_path} "
            f"(local: {item.local_status}, remote: {item.remote_status})"
        )
        if item.local and item.remote:
            _print_yaml_diff(item.local, item.remote, "local", "remote")


def _print_diff_item(item: DiffItem) -> None:
    """Print a two-way DiffItem (backward compat)."""
    status_colors = {
        "added": "green",
        "modified": "yellow",
        "deleted": "red",
        "renamed": "blue",
    }
    color = status_colors.get(item.status, "white")
    display_path = item.file_path or item.entity_id

    console.print(f"[{color}]{item.status}[/{color}] {display_path}")

    if item.status == "modified" and item.local and item.remote:
        _print_yaml_diff(item.remote, item.local, "remote", "local")
    elif item.status == "added" and item.local:
        _print_yaml_content(item.local, "+", "green")
    elif item.status == "deleted" and item.remote:
        _print_yaml_content(item.remote, "-", "red")

    console.print()


def _print_yaml_diff(
    from_data: dict[str, Any], to_data: dict[str, Any], from_label: str, to_label: str
) -> None:
    """Print a unified diff between two YAML representations."""
    import difflib

    # Only what differs: no bookkeeping (`_filename`), and keys the two sides
    # merely order differently shown in the same order.
    from_data = {k: v for k, v in from_data.items() if not k.startswith("_")}
    to_data = {k: v for k, v in to_data.items() if not k.startswith("_")}
    to_data = {
        **{k: to_data[k] for k in from_data if k in to_data},
        **{k: v for k, v in to_data.items() if k not in from_data},
    }

    from_yaml = dump_yaml(from_data).splitlines(keepends=True)
    to_yaml = dump_yaml(to_data).splitlines(keepends=True)

    diff_lines = list(
        difflib.unified_diff(from_yaml, to_yaml, fromfile=from_label, tofile=to_label, lineterm="")
    )

    if diff_lines:
        for line in diff_lines:
            line = line.rstrip("\n")
            if line.startswith("+++") or line.startswith("---"):
                console.print(f"[dim]{line}[/dim]")
            elif line.startswith("@@"):
                console.print(f"[cyan]{line}[/cyan]")
            elif line.startswith("+"):
                console.print(f"[green]{line}[/green]")
            elif line.startswith("-"):
                console.print(f"[red]{line}[/red]")
            else:
                console.print(f"[dim]{line}[/dim]")


def _print_yaml_content(data: dict[str, Any], prefix: str, color: str) -> None:
    """Print YAML content with a prefix on each line."""
    yaml_str = dump_yaml(data)
    for line in yaml_str.splitlines():
        console.print(f"[{color}]{prefix}{line}[/{color}]")


@app.command()
def template(
    template_str: Annotated[
        str,
        typer.Argument(help="Jinja2 template string to render"),
    ],
) -> None:
    """Test a Jinja2 template against Home Assistant."""
    with logfire.span("ha-sync template"):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        asyncio.run(_template(config, template_str))


async def _template(config: SyncConfig, template_str: str) -> None:
    """Render a template against Home Assistant."""
    async with HAClient(config.url, config.token) as client:
        is_valid, result = await client.validate_template(template_str)
        if is_valid:
            console.print(result)
        else:
            console.print(f"[red]Template error:[/red] {result}")
            raise typer.Exit(1)


_UNITS = {"m": 60, "h": 3600, "d": 86400}


def _parse_when(value: str, now: datetime, tz: ZoneInfo) -> datetime:
    """`30m`, `6h` or `7d` before now, or an ISO time (in HA's time zone if it has none)."""
    if match := re.fullmatch(r"(\d+)([mhd])", value.strip()):
        return now - timedelta(seconds=int(match[1]) * _UNITS[match[2]])
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter(f"{value!r}: use 30m, 6h, 7d or an ISO time") from None
    return when if when.tzinfo else when.replace(tzinfo=tz)


@app.command()
def history(
    entities: Annotated[list[str], typer.Argument(help="Entity IDs")],
    since: Annotated[
        str, typer.Option("--since", "-s", help="Start: 30m, 6h, 7d ago, or an ISO time")
    ] = "24h",
    until: Annotated[
        str | None, typer.Option("--until", "-u", help="End, same forms (default: now)")
    ] = None,
    attributes: Annotated[
        bool, typer.Option("--attributes", "-a", help="Also show each change's attributes")
    ] = False,
) -> None:
    """Show the state changes of entities over a period (read-only).

    Times are in Home Assistant's time zone. The first line per entity is its
    state when the period starts. With --attributes, attribute-only changes are
    shown too, timed by when they happened (last_updated).

    History only goes back as far as the recorder keeps it (10 days by
    default), and entities the recorder excludes have none.
    """
    with logfire.span("ha-sync history", entities=entities):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        asyncio.run(_history(config, entities, since, until, attributes))


async def _history(
    config: SyncConfig, entities: list[str], since: str, until: str | None, attributes: bool
) -> None:
    """Print each entity's state changes."""
    async with HAClient(config.url, config.token) as client:
        tz = ZoneInfo((await client.get_config()).get("time_zone") or "UTC")
        now = datetime.now(UTC)
        start = _parse_when(since, now, tz)
        end = _parse_when(until, now, tz) if until else now
        if start >= end:
            raise typer.BadParameter("--since must be before --until")
        found = await client.get_history(entities, start, end, attributes)
        # No history can mean quiet, unrecorded or a typo: only a current
        # state tells the first two from the last.
        unknown = {
            entity_id
            for entity_id, rows in found.items()
            if not rows and await client.get_entity_state(entity_id) is None
        }

    for entity_id, rows in found.items():
        console.print(f"[bold]{escape(entity_id)}[/bold]")
        if entity_id in unknown:
            console.print("  [red]unknown entity[/red]")
            continue
        if not rows:
            console.print("  [dim]no history in this period (unchanged, or not recorded)[/dim]")
            continue
        for i, row in enumerate(rows):
            when = (row.get("last_updated") if attributes else None) or row["last_changed"]
            at = datetime.fromisoformat(when).astimezone(tz)
            mark = "[dim](at start)[/dim] " if i == 0 else ""
            console.print(f"  {at:%Y-%m-%d %H:%M:%S}  {mark}{escape(str(row.get('state')))}")
            if attributes and row.get("attributes"):
                console.print(f"    [dim]{escape(str(row['attributes']))}[/dim]")


@app.command()
def search(
    query: Annotated[
        str,
        typer.Argument(help="Search query (matches entity_id and friendly_name)"),
    ],
    domain: Annotated[
        str | None,
        typer.Option("--domain", "-d", help="Filter by domain (e.g., light, switch)"),
    ] = None,
    state: Annotated[
        str | None,
        typer.Option("--state", "-s", help="Filter by current state (e.g., on, off)"),
    ] = None,
) -> None:
    """Search for entities in Home Assistant."""
    with logfire.span("ha-sync search", query=query):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        asyncio.run(_search(config, query, domain, state))


async def _search(
    config: SyncConfig, query: str, domain: str | None, state_filter: str | None
) -> None:
    """Search for entities in Home Assistant."""
    import fnmatch

    async with HAClient(config.url, config.token) as client:
        # Use entity registry (fast WebSocket call) instead of /api/states
        all_entities = await client.get_entity_registry_cached()

        # Filter by domain
        if domain:
            all_entities = [e for e in all_entities if e["entity_id"].startswith(f"{domain}.")]

        # Filter by query (matches entity_id or name)
        query_lower = query.lower()
        is_glob = "*" in query or "?" in query

        matches = []
        for entity in all_entities:
            entity_id = entity["entity_id"]
            name = entity.get("name") or entity.get("original_name") or ""

            if is_glob:
                if fnmatch.fnmatch(entity_id.lower(), query_lower) or fnmatch.fnmatch(
                    name.lower(), query_lower
                ):
                    matches.append(entity)
            else:
                if query_lower in entity_id.lower() or query_lower in name.lower():
                    matches.append(entity)

        if not matches:
            console.print("[dim]No entities found[/dim]")
            return

        # Fetch states only for matched entities (in parallel)
        async def get_state(entity: dict) -> tuple[dict, dict | None]:
            state = await client.get_entity_state(entity["entity_id"])
            return entity, state

        results = await asyncio.gather(*[get_state(e) for e in matches])

        # Filter by state if requested
        if state_filter:
            results = [(e, s) for e, s in results if s and s.get("state") == state_filter]

        if not results:
            console.print("[dim]No entities found[/dim]")
            return

        # Display results
        table = Table(title=f"Found {len(results)} entities")
        table.add_column("Entity ID", style="cyan", no_wrap=True)
        table.add_column("State", no_wrap=True)
        table.add_column("Name", style="dim", no_wrap=True)
        table.add_column("Attrs", style="dim", no_wrap=True, justify="right")

        _HIDDEN_ATTR_KEYS = {"friendly_name", "icon", "entity_picture"}

        for entity, state in sorted(results, key=lambda r: r[0]["entity_id"]):
            entity_id = entity["entity_id"]
            name = entity.get("name") or entity.get("original_name") or ""
            state_val = state.get("state", "") if state else ""
            friendly_name = state.get("attributes", {}).get("friendly_name", "") if state else name
            attr_keys = sorted(
                k
                for k in (state.get("attributes", {}) if state else {})
                if k not in _HIDDEN_ATTR_KEYS
            )

            # Color state based on value
            if state_val in ("on", "home", "playing", "open"):
                state_display = f"[green]{state_val}[/green]"
            elif state_val in ("off", "not_home", "idle", "closed", "paused"):
                state_display = f"[dim]{state_val}[/dim]"
            elif state_val == "unavailable":
                state_display = f"[red]{state_val}[/red]"
            else:
                state_display = state_val

            table.add_row(
                entity_id,
                state_display,
                friendly_name or name,
                str(len(attr_keys)) if attr_keys else "",
            )

        console.print(table)


@app.command()
def state(
    entity: Annotated[
        str,
        typer.Argument(help="Entity ID (e.g., light.living_room) or file path"),
    ],
) -> None:
    """Get the current state of an entity."""
    with logfire.span("ha-sync state", entity=entity):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        asyncio.run(_state(config, entity))


async def _state(config: SyncConfig, entity: str) -> None:
    """Get entity state."""
    from ha_sync.utils import load_yaml

    # Detect if input is a file path or entity ID
    is_file_path = "/" in entity or entity.endswith(".yaml")

    entity_id: str | None = None

    if is_file_path:
        # Parse file to extract entity ID
        file_path = Path(entity)
        if not file_path.exists():
            console.print(f"[red]File not found:[/red] {entity}")
            raise typer.Exit(1)

        data = load_yaml(file_path)
        if not data:
            console.print(f"[red]Could not parse file:[/red] {entity}")
            raise typer.Exit(1)

        # Determine entity ID based on file location and content
        parts = file_path.parts

        if "automations" in parts:
            # Automations use "id" field with automation. domain
            auto_id = data.get("id")
            if auto_id:
                entity_id = f"automation.{auto_id}"
        elif "scripts" in parts:
            # Scripts use filename as ID
            entity_id = f"script.{file_path.stem}"
        elif "scenes" in parts:
            # Scenes use "id" field
            scene_id = data.get("id")
            if scene_id:
                entity_id = f"scene.{scene_id}"
        elif "helpers" in parts:
            # Helpers: look for entry_id or id field
            helper_id = data.get("id") or data.get("entry_id")
            if helper_id:
                # Determine domain from path
                if "input_boolean" in parts:
                    entity_id = f"input_boolean.{helper_id}"
                elif "input_number" in parts:
                    entity_id = f"input_number.{helper_id}"
                elif "input_select" in parts:
                    entity_id = f"input_select.{helper_id}"
                elif "input_text" in parts:
                    entity_id = f"input_text.{helper_id}"
                elif "input_datetime" in parts:
                    entity_id = f"input_datetime.{helper_id}"
                elif "input_button" in parts:
                    entity_id = f"input_button.{helper_id}"
                elif "timer" in parts:
                    entity_id = f"timer.{helper_id}"
                elif "counter" in parts:
                    entity_id = f"counter.{helper_id}"
                elif "schedule" in parts:
                    entity_id = f"schedule.{helper_id}"
                # For config entry helpers (template, group, etc.),
                # we need to look up entities by config entry ID
                elif "template" in parts or "group" in parts:
                    entry_id = data.get("entry_id")
                    if entry_id:
                        # Look up entity from registry
                        async with HAClient(config.url, config.token) as client:
                            entities = await client.get_entities_for_config_entry(entry_id)
                            if entities:
                                entity_id = entities[0].get("entity_id")

        if not entity_id:
            console.print(f"[red]Could not determine entity ID from file:[/red] {entity}")
            raise typer.Exit(1)

        console.print(f"[dim]File maps to entity:[/dim] {entity_id}")
    else:
        entity_id = entity

    async with HAClient(config.url, config.token) as client:
        state_data = await client.get_entity_state(entity_id)

        if not state_data:
            console.print(f"[red]Entity not found:[/red] {entity_id}")
            raise typer.Exit(1)

        # Display state info
        console.print(f"[bold]Entity:[/bold] {state_data['entity_id']}")
        console.print(f"[bold]State:[/bold] {state_data.get('state', 'unknown')}")
        console.print(f"[bold]Last Changed:[/bold] {state_data.get('last_changed', 'unknown')}")

        attrs = state_data.get("attributes", {})
        if attrs:
            console.print("\n[bold]Attributes:[/bold]")
            for key, value in sorted(attrs.items()):
                console.print(f"  {key}: {value}")


@app.command()
def sync(
    paths: Annotated[
        list[str] | None,
        typer.Argument(help="Paths to sync (e.g., automations/, helpers/template/)"),
    ] = None,
    sync_deletions: Annotated[
        bool,
        typer.Option("--sync-deletions", help="Sync deletions in both directions"),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be synced without making changes"),
    ] = False,
    theirs: Annotated[
        bool,
        typer.Option("--theirs", help="Resolve conflicts by accepting remote changes"),
    ] = False,
    ours: Annotated[
        bool,
        typer.Option("--ours", help="Resolve conflicts by keeping local changes"),
    ] = False,
) -> None:
    """Bidirectional sync using three-way diff (base=last synced, local=disk, remote=HA).

    Computes what changed locally vs remotely since each entity was last
    synced (what ha-sync recorded then, in .git/ha-sync/, else HEAD):
    - Remote-only changes are pulled (written to disk)
    - Local-only changes are pushed (sent to HA)
    - Conflicts (both sides changed) are shown for resolution

    No git stashing is used. Local changes are never overwritten.
    """
    with logfire.span("ha-sync sync", paths=paths, yes=yes, dry_run=dry_run):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        if theirs and ours:
            console.print("[red]Cannot use both --theirs and --ours[/red]")
            raise typer.Exit(1)

        asyncio.run(_sync_three_way(config, paths, sync_deletions, dry_run, yes, theirs, ours))


async def _sync_three_way(
    config: SyncConfig,
    paths: list[str] | None,
    sync_deletions: bool,
    dry_run: bool,
    yes: bool,
    theirs: bool,
    ours: bool,
) -> None:
    """Three-way sync: compute diffs, show preview, execute."""
    if dry_run:
        console.print("[cyan]Dry run mode - showing what would be synced[/cyan]\n")

    console.print("[dim]Fetching remote state...[/dim]")
    state = SyncState.for_checkout(config.url)
    results: list[ThreeWayDiffResult] = []

    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        # Collect three-way diffs per syncer: (syncer, diff, local, HA's)
        syncer_diffs: list[
            tuple[BaseSyncer, ThreeWayDiffResult, dict[str, dict], dict[str, dict]]
        ] = []
        rename_plans: list[RenamePlan] = []

        for syncer, file_filters in syncers_with_filters:
            targets, plan = _plan_renames(syncer, file_filters)
            if plan:
                rename_plans.append(plan)

            base = syncer.get_base_entities()
            local = syncer.get_local_entities()
            remote = await syncer.get_remote_entities()

            tw_result, _ = _compute_syncer_three_way(syncer, base, local, remote, state)
            results.append(tw_result)

            # Apply file filters
            if file_filters:
                tw_result = _filter_three_way_result(tw_result, file_filters, targets)

            syncer_diffs.append((syncer, tw_result, local, remote))

        # Display preview
        refused = _print_refused(results)
        all_local = [item for _, tw, _, _ in syncer_diffs for item in tw.local_only]
        all_remote = [item for _, tw, _, _ in syncer_diffs for item in tw.remote_only]
        all_conflicts = [item for _, tw, _, _ in syncer_diffs for item in tw.conflicts]
        # Deletions only go with --sync-deletions: list them apart, not as pushed.
        local_deletions = [
            item
            for syncer, tw, local, _ in syncer_diffs
            for item in tw.local_only
            if _is_local_deletion(syncer, item, local)
        ]
        if not sync_deletions:
            all_local = [item for item in all_local if item not in local_deletions]
        # A file back at HEAD while HA has what was last pushed: not pushed
        # without --ours, since it would revert HA.
        reverting = [item for item in all_local if item.reverts]
        if not ours:
            all_local = [item for item in all_local if not item.reverts]

        if rename_plans:
            console.print()
            _print_rename_plans(rename_plans)
        moved = _moved_paths(rename_plans)

        console.print("\n[bold]Remote changes (will be pulled):[/bold]\n")
        if all_remote:
            for item in all_remote:
                _print_three_way_item(item, side="remote", moved=moved)
        else:
            console.print("[dim]No remote changes[/dim]")

        console.print("\n[bold]Local changes (will be pushed):[/bold]\n")
        if all_local:
            for item in all_local:
                _print_three_way_item(item, side="local", moved=moved)
        else:
            console.print("[dim]No local changes[/dim]")

        if reverting and not ours:
            console.print(
                "\n[bold yellow]Back at the committed version, not what ha-sync last pushed "
                "(not pushed):[/bold yellow]"
            )
            console.print(f"[dim]{REVERT_HINT}[/dim]\n")
            for item in reverting:
                _print_three_way_item(item, side="local", moved=moved)

        if local_deletions and not sync_deletions:
            console.print("\n[bold]Deleted locally (not pushed without --sync-deletions):[/bold]\n")
            for item in local_deletions:
                _print_three_way_item(item, side="local", moved=moved)

        if all_conflicts:
            console.print(f"\n[bold red]Conflicts ({len(all_conflicts)}):[/bold red]\n")
            for item in all_conflicts:
                _print_three_way_item(item, side="both", moved=moved)
            if not theirs and not ours:
                console.print(
                    "\n[yellow]Use --theirs to accept remote or --ours to keep local[/yellow]"
                )

        if not all_local and not all_remote and not all_conflicts and not rename_plans:
            if refused:
                pass  # Not in sync: something couldn't be compared (named above).
            elif reverting and not ours:
                console.print("\n[dim]Nothing to sync without --ours[/dim]")
            elif local_deletions:
                console.print("\n[dim]Nothing to sync without --sync-deletions[/dim]")
            else:
                console.print("\n[dim]Everything is in sync[/dim]")
            _exit_on_failure(True, refused)
            if reverting and not ours:
                raise typer.Exit(EXIT_HELD_BACK)
            return

        # Stop if conflicts and no resolution strategy
        if all_conflicts and not theirs and not ours and not dry_run:
            console.print(
                "\n[red]Cannot sync with unresolved conflicts.[/red] "
                "Use --theirs or --ours to resolve."
            )
            raise typer.Exit(1)

        if dry_run:
            console.print("\n[cyan]Dry run complete - no changes made[/cyan]")
            _exit_on_failure(True, refused)
            return

        # Ask for confirmation
        if not yes:
            _confirm_or_abort("proceed with sync")

        # Execute sync. Files move to their ids first, so what is pulled next
        # lands in the right file.
        renamed_ok = _apply_rename_plans(rename_plans)
        errors = 0

        for syncer, tw_result, local, remote in syncer_diffs:
            if not tw_result.has_changes:
                continue

            console.print(f"\n[bold]Syncing {syncer.entity_type}s...[/bold]")

            # Remote-only changes are pulled, local-only ones pushed; a
            # conflict goes the way --theirs / --ours says. A dashboard is
            # done per view both ways, in one write and one push.
            to_pull = tw_result.remote_only + (tw_result.conflicts if theirs else [])
            to_push = [i for i in tw_result.local_only if ours or not i.reverts]
            to_push += tw_result.conflicts if ours else []
            if to_pull:
                errors += await _pull_selected(syncer, to_pull, remote, state)
            if to_push:
                errors += await _push_selected(
                    syncer, to_push, local, remote, state, sync_deletions
                )

        if state is not None:
            state.save()
        _exit_on_failure(renamed_ok, errors + refused)
        if reverting and not ours:
            console.print(
                f"\n[yellow]Sync complete, but {len(reverting)} change(s) held back; "
                "see above.[/yellow]"
            )
            raise typer.Exit(EXIT_HELD_BACK)
        console.print("\n[green]Sync complete![/green]")


def _is_local_deletion(
    syncer: BaseSyncer, item: ThreeWayDiffItem, local: dict[str, dict[str, Any]]
) -> bool:
    """Whether a local change deletes something from HA (needs --sync-deletions).

    A view deleted from a dashboard that is still there is a change to that
    dashboard, pushed like any other; only a dashboard gone as a whole is a
    deletion.
    """
    if item.local_status != "deleted":
        return False
    return not isinstance(syncer, DashboardSyncer) or item.entity_id not in local


def _dashboard_push_items(
    syncer: DashboardSyncer,
    items: list[ThreeWayDiffItem],
    local: dict[str, dict[str, Any]],
    remote: dict[str, dict[str, Any]],
) -> list[DiffItem]:
    """Per-view local changes as one push item per dashboard.

    HA saves a dashboard whole, so each item carries what to send: HA's
    dashboard with only these views replaced by the local ones, so neither a
    view left out by a path filter nor one changed in HA is overwritten.
    Status is "modified" when the dashboard exists in HA, "added" only for a
    new one, and "deleted" for one gone locally altogether.
    """
    from ha_sync.utils import relative_path

    result: list[DiffItem] = []
    for dir_name, keys in _dashboard_units(items).items():
        file_path = relative_path(syncer.local_path / dir_name)
        if dir_name not in local:
            if dir_name in remote:
                result.append(
                    DiffItem(dir_name, "deleted", syncer.entity_type, file_path=file_path)
                )
            continue
        result.append(
            DiffItem(
                entity_id=dir_name,
                status="modified" if dir_name in remote else "added",
                entity_type=syncer.entity_type,
                file_path=file_path,
                push_data=syncer.merge_views(remote.get(dir_name), local[dir_name], keys),
                update_meta=META_UNIT in keys,
            )
        )
    return result


def _three_way_to_diff_items(items: list[ThreeWayDiffItem], direction: str) -> list[DiffItem]:
    """Convert ThreeWayDiffItems to DiffItems for push/pull operations.

    Dedupes by entity_id: per-view dashboard diffs produce several items sharing
    one dir-name entity_id, but pushing saves the whole dashboard at once, so we
    must emit a single DiffItem per dashboard. (Non-dashboard entity_ids are
    unique, so dedup is a no-op there.) A "modified" status wins over "added"
    when collapsing, since an existing remote dashboard is being updated.
    """
    by_id: dict[str, DiffItem] = {}
    for item in items:
        status = item.local_status if direction == "push" else item.remote_status

        if status is None:
            continue

        existing = by_id.get(item.entity_id)
        if existing is not None:
            if existing.status == "modified" or status == "modified":
                existing.status = "modified"
            continue

        by_id[item.entity_id] = DiffItem(
            entity_id=item.entity_id,
            status=status,
            entity_type=item.entity_type,
            local=item.local,
            remote=item.remote,
            file_path=item.file_path,
        )
    return list(by_id.values())


@app.command()
def render(
    view_path: Annotated[
        Path,
        typer.Argument(help="Path to dashboard view YAML file"),
    ],
    user: Annotated[
        str | None,
        typer.Option("--user", "-u", help="View as specific user (e.g., douwe)"),
    ] = None,
    output: Annotated[
        str,
        typer.Option("--output", "-o", help="Output format: rich (default) or swiftbar"),
    ] = "rich",
) -> None:
    """Render a Lovelace dashboard view as CLI text."""
    with logfire.span("ha-sync render", view_path=str(view_path), user=user, output=output):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        asyncio.run(_render(config, view_path, user, output))


async def _render(config: SyncConfig, view_path: Path, user: str | None, output: str) -> None:
    """Render a dashboard view."""
    async with HAClient(config.url, config.token) as client:
        if output == "swiftbar":
            from ha_sync.swiftbar import render_view_swiftbar

            await render_view_swiftbar(client, view_path, user)
        else:
            from ha_sync.render import render_view_file

            await render_view_file(client, view_path, user)


@app.command()
def version() -> None:
    """Show version information."""
    console.print(f"ha-sync version {__version__}")


if __name__ == "__main__":
    app()
