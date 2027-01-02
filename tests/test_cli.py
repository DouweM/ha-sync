"""Tests for CLI commands."""

from importlib.metadata import version
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from typer.testing import CliRunner

from ha_sync.cli import (
    _check_file_staleness,
    _compute_syncer_three_way,
    _dashboard_push_items,
    _get_file_path_fn,
    _matches_filter,
    _record_file_states,
    _three_way_to_diff_items,
    app,
)
from ha_sync.sync.base import DiffItem
from ha_sync.sync.dashboards import DashboardSyncer
from ha_sync.sync.templates import TemplateSyncer
from ha_sync.sync.three_way import ThreeWayDiffItem

from .conftest import MockSyncConfig, SampleAutomation, create_automation_file

runner = CliRunner()


class TestDashboardFilePathFilter:
    """A dashboard is a directory of view files. Its three-way diff item must use
    the directory path so that filtering by an individual view file still matches
    the dashboard-level item (otherwise per-view pull/diff silently drops dashboard
    conflicts and reports "No changes" while remote edits exist).
    """

    def test_dashboard_file_path_is_directory(self, sync_config: MockSyncConfig) -> None:
        syncer = DashboardSyncer(MagicMock(), sync_config)
        fp_fn = _get_file_path_fn(syncer, local={"welcome": {}}, remote={"welcome": {}})
        assert fp_fn is not None
        fp = fp_fn("welcome")
        assert fp is not None
        # Directory path, not a fake "welcome.yaml" with a suffix
        assert not fp.endswith(".yaml")
        assert Path(fp).name == "welcome"

    def test_per_view_filter_matches_dashboard_item(self, sync_config: MockSyncConfig) -> None:
        syncer = DashboardSyncer(MagicMock(), sync_config)
        fp_fn = _get_file_path_fn(syncer, local={"welcome": {}}, remote={"welcome": {}})
        assert fp_fn is not None
        fp = fp_fn("welcome")
        assert fp is not None
        view_filter = Path(fp) / "00_oasis.yaml"
        # The conflict on the whole dashboard must surface when pulling one view
        assert _matches_filter(fp, view_filter)


class TestTemplateHelperFilePathFilter:
    """Subtype-based helpers live in a subtype subdirectory
    (helpers/template/binary_sensor/foo.yaml) and use "subtype/entry_id" entity ids.
    The three-way file path must include the subtype dir, otherwise path filters
    never match and diff reports "No differences" despite real local changes.
    """

    def test_file_path_includes_subtype_dir(self, sync_config: MockSyncConfig) -> None:
        syncer = TemplateSyncer(MagicMock(), sync_config)
        local = {
            "binary_sensor/abc123": {
                "subtype": "binary_sensor",
                "_filename": "parcel_today.yaml",
                "entry_id": "abc123",
                "name": "Parcel Today",
            }
        }
        fp_fn = _get_file_path_fn(syncer, local=local, remote={})
        assert fp_fn is not None
        fp = fp_fn("binary_sensor/abc123")
        assert fp is not None
        assert fp.endswith("helpers/template/binary_sensor/parcel_today.yaml")
        assert _matches_filter(fp, Path(fp))

    def test_remote_only_falls_back_to_name(self, sync_config: MockSyncConfig) -> None:
        syncer = TemplateSyncer(MagicMock(), sync_config)
        remote = {
            "sensor/def456": {
                "subtype": "sensor",
                "entry_id": "def456",
                "name": "My Sensor",
            }
        }
        fp_fn = _get_file_path_fn(syncer, local={}, remote=remote)
        assert fp_fn is not None
        fp = fp_fn("sensor/def456")
        assert fp is not None
        assert fp.endswith("helpers/template/sensor/my_sensor.yaml")


class TestDiffCommand:
    """Tests for the diff CLI command."""

    def test_diff_shows_changes(
        self,
        temp_sync_dir: Path,
        sync_config: MockSyncConfig,
    ) -> None:
        """Test that diff command displays differences."""
        create_automation_file(
            temp_sync_dir,
            auto_id="test_auto",
            alias="Test Auto",
        )

        async def mock_diff(remote=None):
            return [
                DiffItem(
                    entity_id="test_auto",
                    status="added",
                    entity_type="automation",
                    local=SampleAutomation.create(auto_id="test_auto", alias="Test Auto"),
                    file_path="automations/test_auto.yaml",
                )
            ]

        mock_syncer = MagicMock()
        mock_syncer.entity_type = "automation"
        mock_syncer.diff = mock_diff

        with (
            patch("ha_sync.cli.get_config") as mock_get_config,
            patch("ha_sync.cli.HAClient") as mock_ha_client_class,
            patch("ha_sync.cli.get_syncers_for_paths", new_callable=AsyncMock) as mock_get_syncers,
            patch("ha_sync.cli.is_git_repo", return_value=False),
        ):
            mock_get_config.return_value = sync_config
            mock_ha_client_class.return_value.__aenter__ = AsyncMock()
            mock_ha_client_class.return_value.__aexit__ = AsyncMock()
            mock_get_syncers.return_value = [(mock_syncer, None)]

            result = runner.invoke(app, ["diff"])

            # Should show the added file
            assert result.exit_code == 0
            assert "test_auto" in result.output or "automations" in result.output


class TestInitCommand:
    """Tests for the init CLI command."""

    def test_init_creates_directories(
        self,
        temp_sync_dir: Path,
    ) -> None:
        """Test that init creates required directories."""
        import os

        # Change to temp directory
        original_cwd = os.getcwd()
        os.chdir(temp_sync_dir)

        try:
            with patch("ha_sync.cli.get_config") as mock_get_config:
                mock_config = MockSyncConfig(
                    base_path=temp_sync_dir,
                    ha_url="http://test:8123",
                    ha_token="test_token",
                )
                mock_get_config.return_value = mock_config

                runner.invoke(app, ["init"])

                # Check directories exist
                assert (temp_sync_dir / "automations").exists()
                assert (temp_sync_dir / "scripts").exists()
                assert (temp_sync_dir / "scenes").exists()
                assert (temp_sync_dir / "dashboards").exists()
        finally:
            os.chdir(original_cwd)


class TestVersionCommand:
    """Tests for the version CLI command."""

    def test_version_matches_installed_distribution(self) -> None:
        """The CLI should track the installed release across version bumps."""
        result = runner.invoke(app, ["version"])

        assert result.exit_code == 0
        assert result.output.strip() == f"ha-sync version {version('ha-sync')}"


class TestStalenessDetection:
    """Tests for staleness detection functionality."""

    def test_record_file_states_captures_mtime(
        self,
        temp_sync_dir: Path,
    ) -> None:
        """Test that _record_file_states captures file modification times."""
        import time

        # Create a test file
        test_file = temp_sync_dir / "test.yaml"
        test_file.write_text("test: data")

        # Wait a moment to ensure mtime is set
        time.sleep(0.01)

        # Create diff items referencing the file
        diff_items = [
            DiffItem(
                entity_id="test",
                status="modified",
                file_path=str(test_file),
            )
        ]

        # Record states
        states = _record_file_states(diff_items)

        # Should have recorded the file's mtime
        assert str(test_file) in states
        assert states[str(test_file)] == test_file.stat().st_mtime

    def test_check_file_staleness_detects_changes(
        self,
        temp_sync_dir: Path,
    ) -> None:
        """Test that _check_file_staleness detects when files change."""
        import time

        # Create a test file
        test_file = temp_sync_dir / "test.yaml"
        test_file.write_text("test: data")

        # Record initial state
        initial_mtime = test_file.stat().st_mtime
        recorded_states = {str(test_file): initial_mtime}

        # Initially should not be stale
        stale = _check_file_staleness(recorded_states)
        assert len(stale) == 0

        # Modify the file
        time.sleep(0.01)  # Ensure mtime changes
        test_file.write_text("test: modified")

        # Should now detect staleness
        stale = _check_file_staleness(recorded_states)
        assert str(test_file) in stale

    def test_check_file_staleness_detects_deletion(
        self,
        temp_sync_dir: Path,
    ) -> None:
        """Test that _check_file_staleness detects when files are deleted."""
        # Create a test file
        test_file = temp_sync_dir / "test.yaml"
        test_file.write_text("test: data")

        # Record initial state
        initial_mtime = test_file.stat().st_mtime
        recorded_states = {str(test_file): initial_mtime}

        # Delete the file
        test_file.unlink()

        # Should detect staleness (file no longer exists)
        stale = _check_file_staleness(recorded_states)
        assert str(test_file) in stale

    def test_record_file_states_handles_missing_file_path(self) -> None:
        """Test that _record_file_states handles diff items without file_path."""
        diff_items = [
            DiffItem(
                entity_id="test",
                status="deleted",
                file_path=None,  # No file path (e.g., remote-only item)
            )
        ]

        # Should not crash, just return empty states
        states = _record_file_states(diff_items)
        assert len(states) == 0

    def test_record_file_states_handles_nonexistent_files(
        self,
        temp_sync_dir: Path,
    ) -> None:
        """Test that _record_file_states handles files that don't exist."""
        diff_items = [
            DiffItem(
                entity_id="test",
                status="deleted",
                file_path=str(temp_sync_dir / "nonexistent.yaml"),
            )
        ]

        # Should not crash, just not record the missing file
        states = _record_file_states(diff_items)
        assert len(states) == 0


def _dash_entity(views: list[dict]) -> dict:
    meta = {"title": "Test", "url_path": "dashboard-test"}
    return {"meta": meta, "config": {"views": views}}


def _v(path: str, cards: list | None = None) -> dict:
    return {"path": path, "title": path.title(), "cards": cards or []}


class TestComputeSyncerThreeWayDispatch:
    """_compute_syncer_three_way routes dashboards through per-view diffing
    and leaves other entity types on the generic engine.
    """

    def test_dashboard_disjoint_edits_auto_merge(self, sync_config: MockSyncConfig) -> None:
        syncer = DashboardSyncer(MagicMock(), sync_config)
        base = {"test": _dash_entity([_v("a"), _v("b")])}
        local = {"test": _dash_entity([_v("a", cards=[{"l": 1}]), _v("b")])}
        remote = {"test": _dash_entity([_v("a"), _v("b", cards=[{"r": 2}])])}

        result, merged = _compute_syncer_three_way(syncer, base, local, remote)

        # No conflict: edits target different views.
        assert not result.conflicts
        assert result.local_only and result.remote_only
        # merged remote for the dashboard combines both edits.
        merged_views = {v["path"]: v for v in merged["test"]["config"]["views"]}
        assert merged_views["a"]["cards"] == [{"l": 1}]
        assert merged_views["b"]["cards"] == [{"r": 2}]

    def test_dashboard_same_view_conflict(self, sync_config: MockSyncConfig) -> None:
        syncer = DashboardSyncer(MagicMock(), sync_config)
        base = {"test": _dash_entity([_v("a")])}
        local = {"test": _dash_entity([_v("a", cards=[{"l": 1}])])}
        remote = {"test": _dash_entity([_v("a", cards=[{"r": 2}])])}

        result, merged = _compute_syncer_three_way(syncer, base, local, remote)

        assert len(result.conflicts) == 1
        # No auto-pull while the same view diverges.
        assert "test" not in merged or merged["test"] == remote["test"]

    def test_non_dashboard_uses_generic_engine(self, sync_config: MockSyncConfig) -> None:
        from ha_sync.sync.automations import AutomationSyncer

        syncer = AutomationSyncer(MagicMock(), sync_config)
        base = {"a": {"id": "a", "alias": "Old"}}
        local = {"a": {"id": "a", "alias": "New"}}
        remote = {"a": {"id": "a", "alias": "Old"}}

        result, merged = _compute_syncer_three_way(syncer, base, local, remote)

        # Generic engine: returns plain remote unchanged, one local_only item.
        assert merged is remote
        assert len(result.local_only) == 1
        assert result.local_only[0].entity_id == "a"


class TestThreeWayToDiffItemsDedup:
    """Per-view dashboard items collapse to one DiffItem per dashboard."""

    def test_dedup_collapses_views_and_prefers_modified(self) -> None:
        items = [
            ThreeWayDiffItem(
                entity_id="test",
                entity_type="dashboard",
                change_location="local_only",
                local_status="added",
                remote_status=None,
                base=None,
                local={"path": "new"},
                remote=None,
            ),
            ThreeWayDiffItem(
                entity_id="test",
                entity_type="dashboard",
                change_location="local_only",
                local_status="modified",
                remote_status=None,
                base={"path": "old"},
                local={"path": "old2"},
                remote=None,
            ),
        ]
        result = _three_way_to_diff_items(items, direction="push")
        assert len(result) == 1
        assert result[0].entity_id == "test"
        assert result[0].status == "modified"

    def test_dashboard_push_items_status_from_remote_presence(self) -> None:
        items = [
            ThreeWayDiffItem(
                entity_id="existing",
                entity_type="dashboard",
                change_location="local_only",
                local_status="added",  # a new view on an existing dashboard
                remote_status=None,
                base=None,
                local={"path": "new"},
                remote=None,
                file_path="dashboards/existing/new.yaml",
            ),
            ThreeWayDiffItem(
                entity_id="brand_new",
                entity_type="dashboard",
                change_location="local_only",
                local_status="added",
                remote_status=None,
                base=None,
                local={"path": "x"},
                remote=None,
                file_path="dashboards/brand_new/x.yaml",
            ),
        ]
        for item in items:
            item.unit = "path:" + item.local["path"]  # type: ignore[index]
        remote = {"existing": {"meta": {}, "config": {"views": [{"path": "old"}]}}}
        local = {
            "existing": {"meta": {}, "config": {"views": [{"path": "old"}, {"path": "new"}]}},
            "brand_new": {"meta": {"title": "B"}, "config": {"views": [{"path": "x"}]}},
        }
        syncer = DashboardSyncer(MagicMock(), MagicMock())
        pushed = _dashboard_push_items(syncer, items, local, remote)
        result = {i.entity_id: i.status for i in pushed}
        # Existing dashboard -> update; brand-new -> create.
        assert result == {"existing": "modified", "brand_new": "added"}
        # Each carries what to send: HA's dashboard plus the local views listed.
        by_id = {i.entity_id: i.push_data for i in pushed}
        assert by_id["existing"] == {
            "meta": {},
            "config": {"views": [{"path": "old"}, {"path": "new"}]},
        }
