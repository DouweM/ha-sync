"""Tests for the history command."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import typer
from typer.testing import CliRunner

from ha_sync.cli import _parse_when, app

from .conftest import MockSyncConfig

runner = CliRunner()
NOW = datetime(2026, 12, 27, 21, 0, tzinfo=UTC)
MX = ZoneInfo("America/Mexico_City")


class TestParseWhen:
    def test_durations(self) -> None:
        assert _parse_when("30m", NOW, MX) == datetime(2026, 12, 27, 20, 30, tzinfo=UTC)
        assert _parse_when("6h", NOW, MX) == datetime(2026, 12, 27, 15, 0, tzinfo=UTC)
        assert _parse_when("7d", NOW, MX) == datetime(2026, 12, 20, 21, 0, tzinfo=UTC)

    def test_naive_iso_is_ha_local_time(self) -> None:
        # 15:00 in Mexico City is 21:00 UTC
        assert _parse_when("2026-12-27T15:00", NOW, MX) == NOW

    def test_iso_with_offset_is_kept(self) -> None:
        assert _parse_when("2026-12-27T21:00:00+00:00", NOW, MX) == NOW

    def test_rejects_anything_else(self) -> None:
        with pytest.raises(typer.BadParameter):
            _parse_when("yesterday", NOW, MX)


class TestHistoryCommand:
    def test_prints_changes_in_ha_time(self, sync_config: MockSyncConfig) -> None:
        client = MagicMock()
        client.get_config = AsyncMock(return_value={"time_zone": "America/Mexico_City"})
        client.get_history = AsyncMock(
            return_value={
                "cover.gate": [
                    {
                        "entity_id": "cover.gate",
                        "state": "closed",
                        "last_changed": "2026-12-27T14:00:00+00:00",
                    },
                    {"state": "open", "last_changed": "2026-12-27T20:30:05+00:00"},
                ],
                "binary_sensor.quiet": [],
            }
        )
        with (
            patch("ha_sync.cli.get_config", return_value=sync_config),
            patch("ha_sync.cli.HAClient") as client_class,
        ):
            client_class.return_value.__aenter__ = AsyncMock(return_value=client)
            client_class.return_value.__aexit__ = AsyncMock(return_value=None)
            result = runner.invoke(
                app, ["history", "cover.gate", "binary_sensor.quiet", "--since", "7d"]
            )

        assert result.exit_code == 0, result.output
        assert "2026-12-27 08:00:00  (at start) closed" in result.output
        assert "2026-12-27 14:30:05  open" in result.output
        assert "no history in this period" in result.output
        assert client.get_history.await_args.args[0] == ["cover.gate", "binary_sensor.quiet"]
