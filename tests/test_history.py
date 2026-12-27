"""Tests for the history command."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import typer
from typer.testing import CliRunner

from ha_sync.cli import _parse_when, app
from ha_sync.client import HAClient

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


class TestGetHistory:
    """What HAClient.get_history asks Home Assistant for."""

    @staticmethod
    def _client(rows: list) -> HAClient:
        client = HAClient("http://test", "token")
        response = MagicMock(is_error=False)
        response.json.return_value = rows
        client._http_client = MagicMock()
        client._http_client.get = AsyncMock(return_value=response)
        return client

    async def test_attributes_asks_for_every_change(self) -> None:
        # HA leaves out attribute-only changes unless significant_changes_only=0
        client = self._client([[{"entity_id": "sun.sun", "state": "above_horizon"}]])
        found = await client.get_history(["sun.sun", "sensor.none"], NOW, NOW, attributes=True)
        params = client._http_client.get.await_args.kwargs["params"]
        assert params["significant_changes_only"] == "0"
        assert "no_attributes" not in params
        assert "minimal_response" not in params
        assert found["sensor.none"] == []

    async def test_default_asks_for_minimal_rows(self) -> None:
        client = self._client([])
        await client.get_history(["sun.sun"], NOW, NOW)
        params = client._http_client.get.await_args.kwargs["params"]
        assert "significant_changes_only" not in params
        assert "no_attributes" in params
        assert "minimal_response" in params


def _client(history: dict, states: dict | None = None) -> MagicMock:
    client = MagicMock()
    client.get_config = AsyncMock(return_value={"time_zone": "America/Mexico_City"})
    client.get_history = AsyncMock(return_value=history)
    current = states or {}
    client.get_entity_state = AsyncMock(side_effect=lambda entity_id: current.get(entity_id))
    return client


def _run(sync_config: MockSyncConfig, client: MagicMock, args: list[str]):
    with (
        patch("ha_sync.cli.get_config", return_value=sync_config),
        patch("ha_sync.cli.HAClient") as client_class,
    ):
        client_class.return_value.__aenter__ = AsyncMock(return_value=client)
        client_class.return_value.__aexit__ = AsyncMock(return_value=None)
        return runner.invoke(app, ["history", *args])


class TestHistoryCommand:
    def test_prints_changes_in_ha_time(self, sync_config: MockSyncConfig) -> None:
        client = _client(
            {
                "cover.gate": [
                    {
                        "entity_id": "cover.gate",
                        "state": "closed",
                        "last_changed": "2026-12-27T14:00:00+00:00",
                    },
                    {"state": "open", "last_changed": "2026-12-27T20:30:05+00:00"},
                ],
                "binary_sensor.quiet": [],
            },
            {"binary_sensor.quiet": {"state": "off"}},
        )
        result = _run(sync_config, client, ["cover.gate", "binary_sensor.quiet", "-s", "7d"])

        assert result.exit_code == 0, result.output
        assert "2026-12-27 08:00:00  (at start) closed" in result.output
        assert "2026-12-27 14:30:05  open" in result.output
        assert "no history in this period" in result.output
        assert "unknown entity" not in result.output
        assert client.get_history.await_args.args[0] == ["cover.gate", "binary_sensor.quiet"]

    def test_unknown_entity_is_not_called_quiet(self, sync_config: MockSyncConfig) -> None:
        client = _client(
            {"sensor.typo": [], "binary_sensor.quiet": []},
            {"binary_sensor.quiet": {"state": "off"}},
        )
        result = _run(sync_config, client, ["sensor.typo", "binary_sensor.quiet"])

        assert result.exit_code == 0, result.output
        typo, quiet = result.output.split("binary_sensor.quiet")
        assert "unknown entity" in typo
        assert "no history in this period" not in typo
        assert "no history in this period" in quiet
        assert "unknown entity" not in quiet

    def test_attributes_shows_attribute_only_changes(self, sync_config: MockSyncConfig) -> None:
        # Same state, new attributes: last_changed stays, last_updated moves.
        client = _client(
            {
                "sun.sun": [
                    {
                        "entity_id": "sun.sun",
                        "state": "above_horizon",
                        "last_changed": "2026-12-27T14:00:00+00:00",
                        "last_updated": "2026-12-27T14:00:00+00:00",
                        "attributes": {"elevation": 10},
                    },
                    {
                        "entity_id": "sun.sun",
                        "state": "above_horizon",
                        "last_changed": "2026-12-27T14:00:00+00:00",
                        "last_updated": "2026-12-27T20:30:05+00:00",
                        "attributes": {"elevation": 30},
                    },
                ]
            }
        )
        result = _run(sync_config, client, ["sun.sun", "--attributes"])

        assert result.exit_code == 0, result.output
        assert "2026-12-27 14:30:05  above_horizon" in result.output
        assert "'elevation': 30" in result.output
        assert client.get_history.await_args.args[3] is True
