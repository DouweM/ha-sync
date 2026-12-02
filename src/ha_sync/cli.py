"""CLI interface for ha-sync."""

import asyncio
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import logfire
import typer
from rich.console import Console
from rich.table import Table

from ha_sync import __version__
from ha_sync.client import HAClient
from ha_sync.config import SyncConfig, get_config
from ha_sync.sync import (
    AutomationSyncer,
    DashboardSyncer,
    GroupSyncer,
    HelperSyncer,
    SceneSyncer,
    ScriptSyncer,
    TemplateSyncer,
)
from ha_sync.sync.base import BaseSyncer, DiffItem
from ha_sync.sync.config_entries import (
    CONFIG_ENTRY_HELPER_DOMAINS,
    ConfigEntrySyncer,
    discover_helper_domains,
)
from ha_sync.sync.three_way import ThreeWayDiffItem, ThreeWayDiffResult, compute_three_way_diff
from ha_sync.utils import (
    dump_yaml,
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
            # Files named one by one: read only what they hold from HA.
            syncer.limit_remote_to_files(syncer_filters[key])
            result.append((syncer, syncer_filters[key]))

    return result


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
    """Check if a file path matches the filter.

    Handles these cases:
    1. file_path starts with filter (e.g., filter="automations/", file_path="automations/foo.yaml")
    2. file_path equals filter exactly
    3. filter is a file within file_path directory (e.g., filter="dashboards/welcome/00_oasis.yaml",
       file_path="dashboards/welcome" - filter is under the file_path directory)
    """
    filter_str = str(file_filter)
    file_path_obj = Path(file_path)

    # Direct match or prefix match
    if file_path.startswith(filter_str) or file_path == filter_str:
        return True

    # Check if filter is a file within the file_path directory
    # This handles dashboards where file_path is a directory like "dashboards/welcome"
    # but the user specifies a file like "dashboards/welcome/00_oasis.yaml"
    if file_filter.suffix and not file_path_obj.suffix:
        # filter is a file, file_path is a directory
        return file_filter.parent == file_path_obj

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
    except (EOFError, KeyboardInterrupt):
        console.print()
        return False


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
            asyncio.run(_pull_three_way(config, paths, sync_deletions, dry_run=dry_run, yes=yes))
        else:
            # Two-way pull: local vs HA, previewed and confirmed
            asyncio.run(_pull_two_way(config, paths, sync_deletions, dry_run=dry_run, yes=yes))


async def _pull_three_way(
    config: SyncConfig,
    paths: list[str] | None,
    sync_deletions: bool,
    dry_run: bool = False,
    yes: bool = False,
) -> None:
    """Three-way pull: only write remote-changed entities, leave local-only alone."""
    if dry_run:
        console.print("[cyan]Dry run mode - no changes will be made[/cyan]\n")

    console.print("[bold]Fetching changes from Home Assistant...[/bold]\n")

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
            tw_result, merged_remote = _compute_syncer_three_way(syncer, base, local, remote)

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
                syncer_diffs.append((syncer, remote_items, conflicts, merged_remote, orphans))

        if not syncer_diffs and not rename_plans:
            console.print("[dim]No changes to pull[/dim]")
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
            return

        # Ask for confirmation
        if not yes and not _ask_confirmation("pull these changes"):
            console.print("[dim]Aborted[/dim]")
            raise typer.Exit(0)

        # Second pass: execute. Files move to their ids first, so what is
        # pulled next lands in (and is compared with) the right file.
        renamed_ok = _apply_rename_plans(rename_plans)

        for syncer, remote_items, _conflicts, remote, orphans in syncer_diffs:
            if not remote_items:
                continue

            console.print(f"\n[bold]Pulling {syncer.entity_type}s...[/bold]")

            # Split into additions/modifications vs deletions
            remote_to_pull = {
                item.entity_id: remote[item.entity_id]
                for item in remote_items
                if item.remote_status != "deleted" and item.entity_id in remote
            }
            remote_deletions = [item for item in remote_items if item.remote_status == "deleted"]

            if remote_to_pull:
                await syncer.pull(
                    sync_deletions=False,
                    dry_run=False,
                    remote=remote_to_pull,
                    report_orphans=False,
                )

            # Handle remote deletions: delete local files
            if remote_deletions:
                _delete_local_files(syncer, remote_deletions)

            _print_orphans(syncer, orphans)

        if not renamed_ok:
            raise typer.Exit(1)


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

        if not yes and not _ask_confirmation("pull these changes"):
            console.print("[dim]Aborted[/dim]")
            raise typer.Exit(0)

        # Files move to their ids first, so what is pulled next lands in the
        # right file and nothing else moves.
        renamed_ok = _apply_rename_plans(rename_plans)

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

            if result.has_errors:
                console.print(f"  [yellow]Completed with {len(result.errors)} errors[/yellow]")
            elif result.has_changes:
                total = len(result.created) + len(result.updated) + len(result.deleted)
                console.print(f"  [green]Synced {total} entities[/green]")

        if not renamed_ok:
            raise typer.Exit(1)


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
) -> None:
    """Push local files to Home Assistant.

    By default, shows a preview of changes and asks for confirmation.
    """
    with logfire.span("ha-sync push", paths=paths, all=all_items, dry_run=dry_run, yes=yes):
        config = get_config()
        if not config.url or not config.token:
            console.print("[red]Missing HA_URL or HA_TOKEN.[/red] Set them in .env file.")
            raise typer.Exit(1)

        if dry_run:
            console.print("[cyan]Dry run mode - no changes will be made[/cyan]\n")
            _print_rename_plans(asyncio.run(_plan_renames_for_paths(config, paths)))
            asyncio.run(_push(config, paths, all_items, sync_deletions, dry_run=True))
            return

        # Get diff preview
        console.print("[bold]Comparing local files with Home Assistant...[/bold]\n")
        diff_items, rename_plans = asyncio.run(
            _get_push_diff(config, paths, all_items, sync_deletions)
        )

        if not diff_items and not rename_plans:
            console.print("[dim]No changes to push[/dim]")
            return

        # Record file states for staleness detection
        file_states = {**_record_file_states(diff_items), **_rename_file_states(rename_plans)}

        # Show preview. Config entry helper files move to their ids first, like
        # pull and sync do, so nothing moves without being listed here.
        _print_rename_plans(rename_plans)
        if diff_items:
            _display_diff_items(diff_items, direction="push", moved=_moved_paths(rename_plans))

        # Ask for confirmation unless --yes
        if not yes and not _ask_confirmation("push these changes"):
            console.print("[dim]Aborted[/dim]")
            raise typer.Exit(0)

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

        # Execute push with pre-computed diff_items to ensure consistency
        if diff_items:
            console.print()
            asyncio.run(
                _push(
                    config, paths, all_items, sync_deletions, dry_run=False, diff_items=diff_items
                )
            )

        if not renamed_ok:
            raise typer.Exit(1)


async def _plan_renames_for_paths(config: SyncConfig, paths: list[str] | None) -> list[RenamePlan]:
    """The rename pass's plans for these paths, from the local files alone."""
    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)
    plans: list[RenamePlan] = []
    for syncer, file_filters in syncers_with_filters:
        _, plan = _plan_renames(syncer, file_filters)
        if plan:
            plans.append(plan)
    return plans


async def _get_push_diff(
    config: SyncConfig, paths: list[str] | None, all_items: bool, sync_deletions: bool
) -> tuple[list[DiffItem], list[RenamePlan]]:
    """Get diff items for push operation, and the rename pass's plans."""
    items: list[DiffItem] = []
    plans: list[RenamePlan] = []
    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)
        for syncer, file_filters in syncers_with_filters:
            targets, plan = _plan_renames(syncer, file_filters)
            if plan:
                plans.append(plan)

            syncer_items = _read_items(syncer, await syncer.diff())

            # Filter based on what push would actually do
            push_items = []
            for item in syncer_items:
                # Include renames, adds, modifies; deletes only if sync_deletions
                include = item.status in ("renamed", "added", "modified")
                include = include or (item.status == "deleted" and sync_deletions)
                if include:
                    push_items.append(item)

            if file_filters:
                push_items = _filter_diff_items(push_items, file_filters, targets)
            items.extend(push_items)
    return items, plans


async def _push(
    config: SyncConfig,
    paths: list[str] | None,
    all_items: bool,
    sync_deletions: bool,
    dry_run: bool,
    diff_items: list[DiffItem] | None = None,
) -> None:
    """Push entities to Home Assistant.

    Args:
        diff_items: Pre-computed diff items to use (skips API call if provided).
    """
    # Group diff_items by entity_type if provided
    items_by_type: dict[str, list[DiffItem]] = {}
    if diff_items:
        for item in diff_items:
            items_by_type.setdefault(item.entity_type, []).append(item)

    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        for syncer, _file_filters in syncers_with_filters:
            # Get pre-computed items for this syncer's entity type
            syncer_items = items_by_type.get(syncer.entity_type) if diff_items else None

            console.print(f"\n[bold]Pushing {syncer.entity_type}s...[/bold]")
            result = await syncer.push(
                force=all_items,
                sync_deletions=sync_deletions,
                dry_run=dry_run,
                diff_items=syncer_items,
            )

            if result.has_errors:
                console.print(f"  [yellow]Completed with {len(result.errors)} errors[/yellow]")
            elif not result.has_changes:
                console.print("  [dim]No changes[/dim]")
            else:
                total = (
                    len(result.created)
                    + len(result.updated)
                    + len(result.deleted)
                    + len(result.renamed)
                )
                console.print(f"  [green]Synced {total} entities[/green]")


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

    Uses three-way diff when in a git repo (base=HEAD, local=disk, remote=HA).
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
    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        all_local: list[ThreeWayDiffItem] = []
        all_remote: list[ThreeWayDiffItem] = []
        all_conflicts: list[ThreeWayDiffItem] = []

        for syncer, file_filters in syncers_with_filters:
            base = syncer.get_base_entities()
            local = syncer.get_local_entities()
            remote = await syncer.get_remote_entities()

            tw_result, _merged = _compute_syncer_three_way(syncer, base, local, remote)

            if file_filters:
                targets, _ = _plan_renames(syncer, file_filters)
                tw_result = _filter_three_way_result(tw_result, file_filters, targets)

            all_local.extend(tw_result.local_only)
            all_remote.extend(tw_result.remote_only)
            all_conflicts.extend(tw_result.conflicts)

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
) -> tuple[ThreeWayDiffResult, dict[str, dict[str, Any]]]:
    """Compute a three-way diff for a syncer, about the entities it read (see _read_items)."""
    result, merged = _compute_syncer_three_way_all(syncer, base, local, remote)
    return (
        ThreeWayDiffResult(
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
) -> tuple[ThreeWayDiffResult, dict[str, dict[str, Any]]]:
    """Compute a three-way diff for a syncer.

    For dashboards, this delegates to per-view three-way diffing so that
    disjoint local/remote view edits auto-merge instead of conflicting. The
    returned second element is a per-dashboard "merged remote" dict (the
    reassembled config to write on pull); for non-dashboard syncers it's the
    plain remote dict, so callers can uniformly pull from it.
    """
    if isinstance(syncer, DashboardSyncer):
        view_diff = syncer.compute_view_three_way(base, local, remote)
        result = ThreeWayDiffResult(
            local_only=view_diff.local_only,
            remote_only=view_diff.remote_only,
            conflicts=view_diff.conflicts,
        )
        # Fall back to raw remote for any dashboard without a merged entry.
        merged = {**remote, **view_diff.merged_remote}
        return result, merged

    norm_fn = _get_normalize_fn(syncer)
    fp_fn = _get_file_path_fn(syncer, local, remote)
    result = compute_three_way_diff(
        base,
        local,
        remote,
        syncer.entity_type,
        normalize_fn=norm_fn,
        file_path_fn=fp_fn,
    )
    return result, remote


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
    """Bidirectional sync using three-way diff (base=HEAD, local=disk, remote=HA).

    Computes what changed locally vs remotely since last commit:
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

    async with HAClient(config.url, config.token) as client:
        syncers_with_filters = await get_syncers_for_paths(client, config, paths)

        # Collect three-way diffs per syncer
        syncer_diffs: list[tuple[BaseSyncer, ThreeWayDiffResult, dict[str, dict]]] = []
        rename_plans: list[RenamePlan] = []

        for syncer, file_filters in syncers_with_filters:
            targets, plan = _plan_renames(syncer, file_filters)
            if plan:
                rename_plans.append(plan)

            base = syncer.get_base_entities()
            local = syncer.get_local_entities()
            remote = await syncer.get_remote_entities()

            tw_result, merged_remote = _compute_syncer_three_way(syncer, base, local, remote)

            # Apply file filters
            if file_filters:
                tw_result = _filter_three_way_result(tw_result, file_filters, targets)

            syncer_diffs.append((syncer, tw_result, merged_remote))

        # Display preview
        all_local = [item for _, tw, _ in syncer_diffs for item in tw.local_only]
        all_remote = [item for _, tw, _ in syncer_diffs for item in tw.remote_only]
        all_conflicts = [item for _, tw, _ in syncer_diffs for item in tw.conflicts]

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

        if all_conflicts:
            console.print(f"\n[bold red]Conflicts ({len(all_conflicts)}):[/bold red]\n")
            for item in all_conflicts:
                _print_three_way_item(item, side="both", moved=moved)
            if not theirs and not ours:
                console.print(
                    "\n[yellow]Use --theirs to accept remote or --ours to keep local[/yellow]"
                )

        if not all_local and not all_remote and not all_conflicts and not rename_plans:
            console.print("\n[dim]Everything is in sync[/dim]")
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
            return

        # Ask for confirmation
        if not yes and not _ask_confirmation("proceed with sync"):
            console.print("[dim]Aborted[/dim]")
            raise typer.Exit(0)

        # Execute sync. Files move to their ids first, so what is pulled next
        # lands in the right file.
        renamed_ok = _apply_rename_plans(rename_plans)

        for syncer, tw_result, remote in syncer_diffs:
            if not tw_result.has_changes:
                continue

            console.print(f"\n[bold]Syncing {syncer.entity_type}s...[/bold]")

            # Pull remote-only changes (additions + modifications)
            if tw_result.remote_only:
                remote_to_pull = {
                    item.entity_id: remote[item.entity_id]
                    for item in tw_result.remote_only
                    if item.remote_status != "deleted" and item.entity_id in remote
                }
                remote_deletions = [
                    item for item in tw_result.remote_only if item.remote_status == "deleted"
                ]

                if remote_to_pull:
                    await syncer.pull(
                        sync_deletions=False,
                        dry_run=False,
                        remote=remote_to_pull,
                        # Local-only files are listed as local changes above.
                        report_orphans=False,
                    )
                if remote_deletions:
                    _delete_local_files(syncer, remote_deletions)

            # Push local-only changes
            if tw_result.local_only:
                if isinstance(syncer, DashboardSyncer):
                    # Per-view items collapse to one DiffItem per dashboard; the
                    # status must reflect whether the *dashboard* exists in HA
                    # (an added view on an existing dashboard is still an update).
                    push_items = _dashboard_push_items(tw_result.local_only, remote)
                else:
                    push_items = _three_way_to_diff_items(tw_result.local_only, direction="push")
                if push_items:
                    await syncer.push(
                        sync_deletions=sync_deletions,
                        dry_run=False,
                        diff_items=push_items,
                    )

            # Handle conflicts
            if tw_result.conflicts:
                if isinstance(syncer, DashboardSyncer):
                    await _resolve_dashboard_conflicts(
                        syncer, tw_result.conflicts, theirs, ours, sync_deletions
                    )
                elif theirs:
                    # Accept remote: pull conflicted entities (additions + modifications)
                    remote_to_pull = {
                        item.entity_id: remote[item.entity_id]
                        for item in tw_result.conflicts
                        if item.entity_id in remote and item.remote_status != "deleted"
                    }
                    remote_deletions = [
                        item for item in tw_result.conflicts if item.remote_status == "deleted"
                    ]
                    if remote_to_pull:
                        await syncer.pull(
                            sync_deletions=False,
                            dry_run=False,
                            remote=remote_to_pull,
                            report_orphans=False,
                        )
                    if remote_deletions:
                        _delete_local_files(syncer, remote_deletions)
                elif ours:
                    # Keep local: push local versions
                    push_items = _three_way_to_diff_items(tw_result.conflicts, direction="push")
                    if push_items:
                        await syncer.push(
                            sync_deletions=sync_deletions,
                            dry_run=False,
                            diff_items=push_items,
                        )

        if not renamed_ok:
            console.print("\n[yellow]Sync complete, but some files weren't renamed.[/yellow]")
            raise typer.Exit(1)
        console.print("\n[green]Sync complete![/green]")


def _dashboard_push_items(
    items: list[ThreeWayDiffItem],
    remote: dict[str, dict[str, Any]],
) -> list[DiffItem]:
    """Collapse per-view dashboard diff items into one DiffItem per dashboard.

    Status is "modified" when the dashboard already exists in HA (so push
    updates it as a unit) and "added" only for brand-new dashboards.
    """
    by_dir: dict[str, DiffItem] = {}
    for item in items:
        dir_name = item.entity_id
        if dir_name in by_dir:
            continue
        status = "modified" if dir_name in remote else "added"
        by_dir[dir_name] = DiffItem(
            entity_id=dir_name,
            status=status,
            entity_type=item.entity_type,
            file_path=item.file_path,
        )
    return list(by_dir.values())


async def _resolve_dashboard_conflicts(
    syncer: DashboardSyncer,
    conflicts: list[ThreeWayDiffItem],
    theirs: bool,
    ours: bool,
    sync_deletions: bool,
) -> None:
    """Resolve per-view dashboard conflicts for --theirs / --ours.

    Recomputes the per-view three-way with the chosen resolution so only the
    conflicted views are taken from the winning side, leaving disjoint edits in
    the same dashboard intact. The merged config is written to disk; for --ours
    it is also pushed so the local resolution reaches HA.
    """
    if not (theirs or ours):
        return

    resolution = "theirs" if theirs else "ours"
    base = syncer.get_base_entities()
    local = syncer.get_local_entities()
    remote = await syncer.get_remote_entities()

    view_diff = syncer.compute_view_three_way(base, local, remote, conflict_resolution=resolution)

    conflicted_dirs = {item.entity_id for item in conflicts}
    merged_to_write = {
        dir_name: data
        for dir_name, data in view_diff.merged_remote.items()
        if dir_name in conflicted_dirs
    }

    if merged_to_write:
        # Write the per-view resolution to disk.
        await syncer.pull(
            sync_deletions=False, dry_run=False, remote=merged_to_write, report_orphans=False
        )

    if ours and conflicted_dirs:
        # Push the (now reconciled) local dashboards back to HA.
        push_items = [
            DiffItem(entity_id=dir_name, status="modified") for dir_name in sorted(conflicted_dirs)
        ]
        await syncer.push(sync_deletions=sync_deletions, dry_run=False, diff_items=push_items)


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
