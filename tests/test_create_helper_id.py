"""Creating a helper gives it the id from its file, not one HA derives from its name.

HA's helper collections ignore a requested id: they slugify the helper's `name` when
it's created and never change the id afterwards. A helper named "Porch Light Left On"
with `id: porch_light` became `input_boolean.porch_light_left_on`, and automations that
reference `input_boolean.porch_light` found nothing.
"""

from typing import Any

import pytest

from ha_sync.client import HAClient, HelperIdError


class FakeHA:
    """Records helper commands and answers like HA: id = slug of the name."""

    def __init__(self, taken: set[str] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.taken = taken or set()

    async def send_command(self, command_type: str, **kwargs: Any) -> Any:
        self.calls.append((command_type, kwargs))
        if command_type.endswith("/create"):
            slug = str(kwargs["name"]).lower().replace(" ", "_")
            new_id = f"{slug}_2" if slug in self.taken else slug
            return {"id": new_id, **kwargs}
        return {}


def _client(fake: FakeHA, monkeypatch: pytest.MonkeyPatch) -> HAClient:
    client = HAClient("http://test", "token")
    monkeypatch.setattr(client, "send_command", fake.send_command)
    return client


@pytest.mark.asyncio
async def test_created_under_the_file_id_then_named(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHA()
    client = _client(fake, monkeypatch)

    created = await client.create_input_boolean(
        {"id": "porch_light", "name": "Porch Light Left On", "icon": "mdi:lightbulb"}
    )

    assert created["id"] == "porch_light"
    assert fake.calls == [
        ("input_boolean/create", {"name": "porch_light", "icon": "mdi:lightbulb"}),
        (
            "input_boolean/update",
            {
                "input_boolean_id": "porch_light",
                "name": "Porch Light Left On",
                "icon": "mdi:lightbulb",
            },
        ),
    ]


@pytest.mark.asyncio
async def test_name_matching_the_id_needs_no_update(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHA()
    client = _client(fake, monkeypatch)

    created = await client.create_input_boolean({"id": "porch_light", "name": "Porch Light"})

    assert created["id"] == "porch_light"
    assert [c for c, _ in fake.calls] == ["input_boolean/create"]


@pytest.mark.asyncio
async def test_taken_id_fails_and_leaves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHA(taken={"porch_light"})
    client = _client(fake, monkeypatch)

    with pytest.raises(HelperIdError, match="porch_light_2"):
        await client.create_input_boolean({"id": "porch_light", "name": "Porch Light Left On"})

    assert fake.calls[-1] == ("input_boolean/delete", {"input_boolean_id": "porch_light_2"})


@pytest.mark.asyncio
async def test_without_an_id_is_created_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHA()
    client = _client(fake, monkeypatch)

    created = await client.create_input_boolean({"name": "Porch Light Left On"})

    assert created["id"] == "porch_light_left_on"
    assert [c for c, _ in fake.calls] == ["input_boolean/create"]


@pytest.mark.asyncio
async def test_taken_id_fails_when_the_name_already_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeHA(taken={"porch_light"})
    client = _client(fake, monkeypatch)

    with pytest.raises(HelperIdError, match="porch_light_2"):
        await client.create_input_boolean({"id": "porch_light", "name": "Porch Light"})

    assert fake.calls == [
        ("input_boolean/create", {"name": "Porch Light"}),
        ("input_boolean/delete", {"input_boolean_id": "porch_light_2"}),
    ]
