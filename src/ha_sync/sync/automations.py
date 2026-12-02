"""Automation sync implementation."""

from pathlib import Path
from typing import Any

import logfire
import yaml
from rich.console import Console

from ha_sync.client import HAClient
from ha_sync.config import SyncConfig
from ha_sync.models import Automation
from ha_sync.utils import (
    dump_yaml,
    filename_from_name,
    git_list_files,
    git_read_file,
    load_yaml,
    relative_path,
)

from .base import BaseSyncer, DiffItem, SyncResult, claim_filename, file_owners

console = Console()


class AutomationSyncer(BaseSyncer):
    """Syncer for Home Assistant automations."""

    entity_type = "automation"

    def __init__(self, client: HAClient, config: SyncConfig) -> None:
        super().__init__(client, config)

    @property
    def local_path(self) -> Path:
        return self.config.automations_path

    async def get_remote_entities(self) -> dict[str, dict[str, Any]]:
        """Get all automations from Home Assistant.

        The REST config endpoint is the authority (it reads automations.yaml,
        and 404s automations defined elsewhere, which ha-sync leaves alone),
        but it costs HA 100-200 ms per automation, mostly one at a time. So the
        loaded configs are fetched over the WebSocket first (milliseconds for
        all of them), and one that is identical to its local file is taken as
        read: an automation identical to the file ha-sync wrote for it came
        from automations.yaml. Everything else (new, changed, not loaded) is
        read over REST, as before. In the usual diff that leaves only what
        changed for REST.
        """
        with logfire.span("Fetch remote automations"):
            automation_ids = [i for i in await self.client.get_automations() if self._was_read(i)]
            live = await self.client.get_automation_live_configs(automation_ids)
            local = self.get_local_entities()
            unchanged = {
                auto_id
                for auto_id, config in live.items()
                if auto_id in local and self._same(auto_id, config, local[auto_id])
            }
            read = await self._read_configs(
                [i for i in automation_ids if i not in unchanged],
                self.client.get_automation_config,
            )
            result = {
                auto_id: live[auto_id] if auto_id in unchanged else read[auto_id]
                for auto_id in automation_ids
                if auto_id in unchanged or auto_id in read
            }
            logfire.info(
                "Found {count} automations ({rest} read over REST)",
                count=len(result),
                rest=len(automation_ids) - len(unchanged),
            )
            return result

    @staticmethod
    def _same(auto_id: str, remote: dict[str, Any], local: dict[str, Any]) -> bool:
        """Whether a remote config and a local file say the same (as diff compares them)."""
        try:
            return Automation.normalize({"id": auto_id, **remote}) == Automation.normalize(
                {k: v for k, v in local.items() if not k.startswith("_")}
            )
        except Exception:
            return False

    def _ids_in_data(self, path: Path, data: dict[str, Any]) -> set[str] | None:
        auto_id = data.get("id")
        return {auto_id} if auto_id else None

    @staticmethod
    def _id_in(path: Path, data: dict[str, Any] | None) -> str | None:
        """The id a local file holds (automations take it only from the content)."""
        return data.get("id") if data else None

    def get_local_entities(self) -> dict[str, dict[str, Any]]:
        """Get all local automation files."""
        result: dict[str, dict[str, Any]] = {}

        if not self.local_path.exists():
            return result

        for yaml_file in self.local_path.glob("*.yaml"):
            data = load_yaml(yaml_file)
            if data and isinstance(data, dict):
                # ID must come from file content
                auto_id = data.get("id")
                if auto_id:
                    # Store filename for later reference
                    data["_filename"] = yaml_file.name
                    result[auto_id] = data

        return result

    def get_base_entities(self) -> dict[str, dict[str, Any]]:
        """Get automation entities from git HEAD."""
        if not self._can_read_base():
            return {}

        result: dict[str, dict[str, Any]] = {}
        files = git_list_files(str(self.local_path))

        for file_path in files:
            if not file_path.endswith(".yaml"):
                continue
            content = git_read_file(file_path)
            if not content:
                continue
            data = yaml.safe_load(content)
            if data and isinstance(data, dict):
                auto_id = data.get("id")
                if auto_id:
                    data["_filename"] = Path(file_path).name
                    result[auto_id] = data

        return result

    @logfire.instrument("Pull automations")
    async def pull(
        self,
        sync_deletions: bool = False,
        dry_run: bool = False,
        remote: dict[str, Any] | None = None,
        report_orphans: bool = True,
    ) -> SyncResult:
        """Pull automations from Home Assistant to local files."""
        result = SyncResult(created=[], updated=[], deleted=[], renamed=[], errors=[])

        if not dry_run:
            self.local_path.mkdir(parents=True, exist_ok=True)
        if remote is None:
            remote = await self.get_remote_entities()
        local = self.get_local_entities()

        # Every file on disk and every name handed out below, by owner, so a
        # new automation never lands on another's file (see claim_filename).
        owners = file_owners(self.local_path, self._id_in)

        with logfire.span("Write local files", dry_run=dry_run):
            for auto_id, config in remote.items():
                alias = config.get("alias", "")

                # Ensure ID is in config
                if "id" not in config:
                    config = {"id": auto_id, **config}

                # Validate and order through Pydantic model
                ordered = Automation.normalize(config)

                # Determine filename - use existing if updating, else create from alias
                if auto_id in local and "_filename" in local[auto_id]:
                    filename = local[auto_id]["_filename"]
                else:
                    # Taken by another automation: `{slug}-{id}.yaml` instead
                    filename = claim_filename(owners, filename_from_name(alias, auto_id), auto_id)

                file_path = self.local_path / filename
                rel_path = relative_path(file_path)

                if auto_id in local:
                    # Check if content changed (exclude _filename metadata)
                    local_config = {
                        k: v for k, v in local[auto_id].items() if not k.startswith("_")
                    }
                    local_normalized = Automation.normalize(local_config)
                    if ordered != local_normalized:
                        if dry_run:
                            console.print(f"  [cyan]Would update[/cyan] {rel_path}")
                        else:
                            dump_yaml(ordered, file_path)
                            console.print(f"  [yellow]Updated[/yellow] {rel_path}")
                        result.updated.append(auto_id)
                else:
                    if dry_run:
                        console.print(f"  [cyan]Would create[/cyan] {rel_path}")
                    else:
                        dump_yaml(ordered, file_path)
                        console.print(f"  [green]Created[/green] {rel_path}")
                    result.created.append(auto_id)

            # Delete local files that don't exist in remote
            if sync_deletions:
                for auto_id, local_data in local.items():
                    if auto_id not in remote and self._was_read(auto_id):
                        filename = local_data.get("_filename")
                        if filename:
                            file_path = self.local_path / filename
                            if file_path.exists():
                                rel_path = relative_path(file_path)
                                if dry_run:
                                    console.print(f"  [cyan]Would delete[/cyan] {rel_path}")
                                else:
                                    file_path.unlink()
                                    console.print(f"  [red]Deleted[/red] {rel_path}")
                                result.deleted.append(auto_id)
            else:
                # Warn about local files without remote counterpart
                orphaned = [aid for aid in local if aid not in remote and self._was_read(aid)]
                if orphaned and report_orphans:
                    console.print(
                        f"  [dim]{len(orphaned)} local file(s) not in HA "
                        "(use --sync-deletions to remove)[/dim]"
                    )

        return result

    @logfire.instrument("Push automations")
    async def push(
        self,
        force: bool = False,
        sync_deletions: bool = False,
        dry_run: bool = False,
        diff_items: list[DiffItem] | None = None,
    ) -> SyncResult:
        """Push local automations to Home Assistant.

        Args:
            force: If True, push all local entities regardless of changes.
            sync_deletions: If True, delete remote entities not in local files.
            dry_run: If True, only show what would be done without making changes.
            diff_items: Pre-computed diff items. If provided (and force=False),
                       these are used directly without recomputing. This ensures
                       the actual push matches the diff that was shown to the user.
        """
        result = SyncResult(created=[], updated=[], deleted=[], renamed=[], errors=[])
        self._remote_ids = None  # push decides on everything (see limit_remote_to_files)

        local = self.get_local_entities()

        # Determine whether we need to fetch remote entities
        # Only fetch if: force mode (need to rebuild diff), or no diff_items provided
        need_remote = force or diff_items is None
        remote: dict[str, Any] | None = None
        if need_remote:
            remote = await self.get_remote_entities()

        # When force=True, push all local items; otherwise only push changed items
        if force:
            assert remote is not None  # Guaranteed by need_remote logic
            # Build diff items for all local entities
            diff_items = []
            for auto_id, local_config in local.items():
                local_clean = {k: v for k, v in local_config.items() if not k.startswith("_")}
                if auto_id in remote:
                    diff_items.append(
                        DiffItem(
                            entity_id=auto_id,
                            status="modified",
                            local=local_clean,
                            remote=remote[auto_id],
                        )
                    )
                else:
                    diff_items.append(
                        DiffItem(entity_id=auto_id, status="added", local=local_clean)
                    )
            # Add deletions if sync_deletions
            if sync_deletions:
                for auto_id in remote:
                    if auto_id not in local:
                        diff_items.append(
                            DiffItem(entity_id=auto_id, status="deleted", remote=remote[auto_id])
                        )
        elif diff_items is None:
            # No pre-computed diff provided, compute fresh
            assert remote is not None  # Guaranteed by need_remote logic
            diff_items = await self.diff(remote=remote)
            if not diff_items:
                console.print("  [dim]No changes to push[/dim]")
                return result
        # else: Use the provided diff_items directly (the key fix!)

        # Track files to rename after successful push
        files_to_rename: list[tuple[Path, Path]] = []

        # Process only changed items from diff
        with logfire.span("Save to remote"):
            for item in diff_items:
                auto_id = item.entity_id

                if item.status == "added":
                    config = local.get(auto_id, {})
                    # Normalize to ensure consistent format (singular -> plural fields)
                    # Exclude 'id' from body - it's already in the URL path
                    push_config = {
                        k: v
                        for k, v in Automation.normalize(
                            {k: v for k, v in config.items() if not k.startswith("_")}
                        ).items()
                        if k != "id"
                    }
                    alias = config.get("alias", "")
                    current_filename = config.get("_filename", "")
                    file_path = self.local_path / (
                        current_filename or filename_from_name(alias, auto_id)
                    )
                    rel_path = relative_path(file_path)

                    try:
                        if dry_run:
                            console.print(f"  [cyan]Would create[/cyan] {rel_path}")
                            result.created.append(auto_id)
                        else:
                            await self.client.save_automation_config(auto_id, push_config)
                            result.created.append(auto_id)
                            console.print(f"  [green]Created[/green] {rel_path}")

                        # Check if file should be renamed to match alias
                        if move := self.alias_rename(auto_id, config):
                            files_to_rename.append(move)

                    except Exception as e:
                        result.errors.append((auto_id, str(e)))
                        console.print(f"  [red]Error[/red] {rel_path}: {e}")

                elif item.status == "modified":
                    config = local.get(auto_id, {})
                    # Normalize to ensure consistent format (singular -> plural fields)
                    # Exclude 'id' from body - it's already in the URL path
                    push_config = {
                        k: v
                        for k, v in Automation.normalize(
                            {k: v for k, v in config.items() if not k.startswith("_")}
                        ).items()
                        if k != "id"
                    }
                    alias = config.get("alias", "")
                    current_filename = config.get("_filename", "")
                    file_path = self.local_path / (
                        current_filename or filename_from_name(alias, auto_id)
                    )
                    rel_path = relative_path(file_path)

                    try:
                        if dry_run:
                            console.print(f"  [cyan]Would update[/cyan] {rel_path}")
                            result.updated.append(auto_id)
                        else:
                            await self.client.save_automation_config(auto_id, push_config)
                            result.updated.append(auto_id)
                            console.print(f"  [yellow]Updated[/yellow] {rel_path}")

                        # Check if file should be renamed to match alias
                        if move := self.alias_rename(auto_id, config):
                            files_to_rename.append(move)

                    except Exception as e:
                        result.errors.append((auto_id, str(e)))
                        console.print(f"  [red]Error[/red] {rel_path}: {e}")

                elif item.status == "renamed" and item.new_id:
                    # The `id` in a file changed: HA has no rename, so the new
                    # id is created and the old one deleted, in that order (a
                    # failed create leaves the old automation running).
                    new_id = item.new_id
                    config = local.get(new_id, {})
                    push_config = {
                        k: v
                        for k, v in Automation.normalize(
                            {k: v for k, v in config.items() if not k.startswith("_")}
                        ).items()
                        if k != "id"
                    }
                    rel_path = relative_path(
                        self.local_path / config.get("_filename", f"{new_id}.yaml")
                    )
                    try:
                        if dry_run:
                            console.print(
                                f"  [cyan]Would re-create[/cyan] {rel_path} as {new_id} "
                                f"(deleting {auto_id})"
                            )
                        else:
                            await self.client.save_automation_config(new_id, push_config)
                            await self.client.delete_automation(auto_id)
                            console.print(
                                f"  [blue]Renamed[/blue] {rel_path} ({auto_id} -> {new_id})"
                            )
                        result.renamed.append((auto_id, new_id))
                    except Exception as e:
                        result.errors.append((auto_id, str(e)))
                        console.print(f"  [red]Error renaming[/red] {rel_path}: {e}")

                elif item.status == "deleted" and sync_deletions:
                    alias = item.remote.get("alias", "") if item.remote else ""
                    file_path = self.local_path / filename_from_name(alias, auto_id)
                    rel_path = relative_path(file_path)
                    try:
                        if dry_run:
                            console.print(f"  [cyan]Would delete[/cyan] {rel_path}")
                            result.deleted.append(auto_id)
                        else:
                            await self.client.delete_automation(auto_id)
                            result.deleted.append(auto_id)
                            console.print(f"  [red]Deleted[/red] {rel_path}")
                    except Exception as e:
                        result.errors.append((auto_id, str(e)))
                        console.print(f"  [red]Error deleting[/red] {rel_path}: {e}")

        # Reload automations if we made changes
        if not dry_run and result.has_changes:
            try:
                await self.client.reload_automations()
                console.print("  [dim]Reloaded automations[/dim]")
            except Exception as e:
                console.print(f"  [red]Error reloading[/red]: {e}")

        # Rename files to match aliases (after successful push)
        if not dry_run:
            for old_path, new_path in files_to_rename:
                try:
                    old_path.rename(new_path)
                    result.renamed.append((old_path.name, new_path.name))
                    old_rel = relative_path(old_path)
                    new_rel = relative_path(new_path)
                    console.print(f"  [blue]Renamed[/blue] {old_rel} -> {new_rel}")
                except Exception as e:
                    old_rel = relative_path(old_path)
                    console.print(f"  [red]Error renaming[/red] {old_rel}: {e}")
        elif files_to_rename:
            for old_path, new_path in files_to_rename:
                old_rel = relative_path(old_path)
                new_rel = relative_path(new_path)
                console.print(f"  [cyan]Would rename[/cyan] {old_rel} -> {new_rel}")

        # Warn about remote items without local counterpart
        # Only show if we have remote data (not when using pre-computed diff_items)
        if not sync_deletions and remote is not None:
            orphaned = [aid for aid in remote if aid not in local]
            if orphaned:
                console.print(
                    f"  [dim]{len(orphaned)} remote item(s) not in local files "
                    "(use --sync-deletions to remove)[/dim]"
                )

        return result

    def id_changes(
        self, base: dict[str, dict[str, Any]], local: dict[str, dict[str, Any]]
    ) -> dict[str, str]:
        """Old id -> new id, for each file whose `id` changed since `base`.

        `base` is what each id's file held before: HEAD, and what ha-sync last
        pushed (an id changed and committed but not pushed is only there).
        An automation is keyed by the `id` inside its file, so editing that
        id reads as one automation deleted and another created; push treats
        it as the rename it is (see the "renamed" status in push). The caller
        checks HA has the old id and not the new one.
        """
        gone = {data.get("_filename"): old for old, data in base.items() if old not in local}
        return {
            gone[data["_filename"]]: new
            for new, data in local.items()
            if data.get("_filename") in gone
        }

    def alias_rename(self, auto_id: str, config: dict[str, Any]) -> tuple[Path, Path] | None:
        """Where pushing this automation moves its file to match its alias, if anywhere.

        Push previews list it too (`old -> new`), so nothing moves unannounced.
        """
        alias = config.get("alias", "")
        current_filename = config.get("_filename", "")
        if not (current_filename and alias):
            return None
        expected_filename = filename_from_name(alias, auto_id)
        if current_filename == expected_filename:
            return None
        old_path = self.local_path / current_filename
        new_path = self.local_path / expected_filename
        if old_path.exists() and not new_path.exists():
            return old_path, new_path
        return None

    @logfire.instrument("Diff automations")
    async def diff(self, remote: dict[str, dict[str, Any]] | None = None) -> list[DiffItem]:
        """Compare local automations with remote.

        Args:
            remote: Optional pre-fetched remote entities. If not provided, will fetch.
        """
        items: list[DiffItem] = []

        if remote is None:
            remote = await self.get_remote_entities()
        local = self.get_local_entities()

        # Check for additions and modifications
        for auto_id, local_config in local.items():
            # Remove internal metadata for comparison
            local_clean = {k: v for k, v in local_config.items() if not k.startswith("_")}
            filename = local_config.get(
                "_filename", filename_from_name(local_config.get("alias", ""), auto_id)
            )
            file_path = self.local_path / filename
            rel_path = relative_path(file_path)

            if auto_id not in remote:
                items.append(
                    DiffItem(
                        entity_id=auto_id,
                        status="added",
                        local=local_clean,
                        file_path=rel_path,
                    )
                )
            else:
                # Compare configs
                remote_config = remote[auto_id]
                # Add id to remote config for comparison (like pull does)
                if "id" not in remote_config:
                    remote_config = {"id": auto_id, **remote_config}

                # Normalize both through Pydantic for consistent comparison
                local_normalized = Automation.normalize(local_clean)
                remote_normalized = Automation.normalize(remote_config)

                if local_normalized != remote_normalized:
                    items.append(
                        DiffItem(
                            entity_id=auto_id,
                            status="modified",
                            local=local_normalized,
                            remote=remote_normalized,
                            file_path=rel_path,
                        )
                    )

        # Check for deletions
        for auto_id in remote:
            if auto_id not in local:
                alias = remote[auto_id].get("alias", "")
                filename = filename_from_name(alias, auto_id)
                file_path = self.local_path / filename
                rel_path = relative_path(file_path)
                items.append(
                    DiffItem(
                        entity_id=auto_id,
                        status="deleted",
                        remote=remote[auto_id],
                        file_path=rel_path,
                    )
                )

        return items
