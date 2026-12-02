"""Tests for `ha-sync validate` and the checks behind it."""

import asyncio
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from ha_sync.cli import app
from ha_sync.sync.base import DiffItem
from ha_sync.utils import dump_yaml
from ha_sync.validation import (
    TemplateRef,
    clean_render_error,
    collect_templates,
    config_entry_helper_errors,
    find_template_conditions,
    is_genuine_error,
    loaded_names,
    render_templates,
    template_syntax_error,
)

from .conftest import MockSyncConfig

runner = CliRunner()


def _by_path(refs: list[TemplateRef]) -> dict[str, TemplateRef]:
    return {ref.path: ref for ref in refs}


class TestLoadedNames:
    def test_excludes_what_the_template_binds(self) -> None:
        template = (
            "{% from 'people.jinja' import who as w %}{% import 'x.jinja' as x %}"
            "{% set a = 1 %}{% set ns = namespace(n=0) %}"
            "{% macro m(arg) %}{{ arg }}{{ caller() }}{% endmacro %}"
            "{% for item in states.light %}{{ loop.index }}{{ item }}{% endfor %}"
            "{{ a }}{{ w() }}{{ x.y }}{{ m(1) }}{{ whoo }}{{ trigger.id }}"
            "{{ 1 | float(0) }}{{ 'a' is match('a') }}"
        )
        assert loaded_names(template) == {"namespace", "states", "whoo", "trigger"}

    def test_names_tested_for_definedness_are_not_counted(self) -> None:
        template = (
            "{% if foo is defined %}{{ foo }}{% endif %}"
            "{{ bar if bar is not undefined else 0 }}{{ baz }}"
        )
        assert loaded_names(template) == {"baz"}

    def test_bare_name_in_condition(self) -> None:
        assert loaded_names("{% if whoo == 'Douwe' %}x{% endif %}") == {"whoo"}


class TestTemplateSyntax:
    def test_valid_template_with_ha_filters_tests_and_globals(self) -> None:
        # Parsing doesn't resolve filters, tests or globals, so HA's own are fine
        template = (
            "{% from 'people.jinja' import who %}"
            "{{ states('sensor.x') | float(0) | round(1) }}"
            "{{ 'a' is match('a') }}{{ now() | as_timestamp(default=0) }}"
        )
        assert template_syntax_error(template) is None

    def test_loop_controls_parse(self) -> None:
        assert template_syntax_error("{% for x in [1] %}{% break %}{% endfor %}") is None

    def test_unbalanced_expression(self) -> None:
        error = template_syntax_error("{{ (1 }}")
        assert error is not None
        assert "syntax error" in error

    def test_unclosed_block(self) -> None:
        error = template_syntax_error("{% if x %}yes")
        assert error is not None
        assert "endif" in error


class TestCollectAutomationTemplates:
    def test_stubs_trigger_this_repeat_wait(self) -> None:
        data = {
            "id": "a",
            "alias": "A",
            "triggers": [{"trigger": "state", "entity_id": "x", "id": "turned_on"}],
            "actions": [{"action": "notify.x", "data": {"message": "{{ trigger.id }}"}}],
        }
        (ref,) = collect_templates(data, "automations/a.yaml", "automation")
        assert ref.path == "actions[0].data.message"
        assert ref.location == "automations/a.yaml:actions[0].data.message"
        for name in ("trigger", "this", "repeat", "wait", "context"):
            assert name in ref.variables
        assert ref.variables["trigger"]["id"] == "turned_on"

    def test_variables_defined_before_use_in_document_order(self) -> None:
        data = {
            "id": "a",
            "alias": "A",
            "actions": [
                {"action": "x.y", "data": {"m": "{{ early }}"}},
                {"variables": {"first": "{{ 1 }}", "second": "{{ first + 1 }}"}},
                {"action": "x.y", "data": {"m": "{{ second }}"}},
            ],
        }
        refs = _by_path(collect_templates(data, "a.yaml", "automation"))
        assert "first" not in refs["actions[0].data.m"].variables
        # Within a block, each entry sees the ones before it
        assert "first" not in refs["actions[1].variables.first"].variables
        assert "first" in refs["actions[1].variables.second"].variables
        assert "second" not in refs["actions[1].variables.second"].variables
        assert {"first", "second"} <= set(refs["actions[2].data.m"].variables)

    def test_automation_and_trigger_variables_are_defined_everywhere(self) -> None:
        # ha-sync writes automation-level `variables` after `actions`
        data = {
            "id": "a",
            "alias": "A",
            "triggers": [{"trigger": "event", "event_type": "x", "variables": {"kind": "x"}}],
            "trigger_variables": {"limit": 3},
            "actions": [{"action": "x.y", "data": {"m": "{{ kind }} {{ notice }} {{ limit }}"}}],
            "variables": {"notice": {"url": "/x", "tag": "t"}, "late": "{{ 1 }}"},
        }
        refs = _by_path(collect_templates(data, "a.yaml", "automation"))
        variables = refs["actions[0].data.m"].variables
        # A constant is passed as itself, so `dict(notice, ...)` works
        assert variables["notice"] == {"url": "/x", "tag": "t"}
        assert variables["kind"] == "x"
        assert variables["limit"] == 3
        # A template can't be known; it gets a stub
        assert variables["late"] == {}

    def test_response_variable(self) -> None:
        data = {
            "id": "a",
            "alias": "A",
            "actions": [
                {"action": "weather.get_forecasts", "response_variable": "forecast"},
                {"action": "x.y", "data": {"m": "{{ forecast }}"}},
            ],
        }
        (ref,) = collect_templates(data, "a.yaml", "automation")
        assert "forecast" in ref.variables

    def test_strings_in_nested_lists(self) -> None:
        data = {"id": "a", "alias": "A", "actions": [{"x": [["{{ 1 }}"]]}]}
        (ref,) = collect_templates(data, "a.yaml", "automation")
        assert ref.path == "actions[0].x[0][0]"

    def test_for_each_item_is_the_first_listed(self) -> None:
        data = {
            "id": "a",
            "alias": "A",
            "actions": [
                {
                    "repeat": {
                        "for_each": [{"record": "sensor.x"}, {"record": "sensor.y"}],
                        "sequence": [{"variables": {"held": "{{ repeat.item.record }}"}}],
                    }
                },
                {"action": "x.y", "data": {"m": "{{ held }} {{ repeat.index }}"}},
            ],
        }
        refs = _by_path(collect_templates(data, "a.yaml", "automation"))
        inside = refs["actions[0].repeat.sequence[0].variables.held"].variables
        assert inside["repeat"]["item"] == {"record": "sensor.x"}
        after = refs["actions[1].data.m"].variables
        assert "held" in after
        assert after["repeat"]["item"] is None


class TestCollectScriptTemplates:
    def test_fields_are_defined(self) -> None:
        data = {
            "alias": "S",
            "fields": {"who": {"selector": {"text": None}}, "count": {"default": 2}},
            "sequence": [{"action": "x.y", "data": {"m": "{{ who }} {{ count }}"}}],
        }
        (ref,) = collect_templates(data, "scripts/s.yaml", "script")
        assert ref.variables["count"] == 2
        assert "who" in ref.variables
        assert "trigger" not in ref.variables

    def test_template_switch_helper_sequences_have_wait(self) -> None:
        data = {
            "name": "Lock",
            "turn_on": [
                {"if": [{"condition": "template", "value_template": "{{ wait.trigger }}"}]}
            ],
        }
        (ref,) = collect_templates(data, "helpers/template/switch/x.yaml", "helper")
        assert "wait" in ref.variables
        assert "this" in ref.variables


class TestCollectDashboardTemplates:
    def test_card_entity_config_and_user(self) -> None:
        view = {
            "cards": [
                {
                    "type": "custom:mushroom-template-card",
                    "entity": "light.x",
                    "primary": "{{ states(entity) }} {{ user }}",
                }
            ]
        }
        (ref,) = collect_templates(view, "dashboards/d/00_v.yaml", "dashboard")
        assert ref.variables["entity"] == "light.x"
        assert ref.variables["config"]["type"] == "custom:mushroom-template-card"
        assert "user" in ref.variables

    def test_nearest_card_is_config(self) -> None:
        view = {
            "cards": [
                {
                    "type": "vertical-stack",
                    "cards": [{"type": "markdown", "entity": "sensor.y", "content": "{{ 1 }}"}],
                }
            ]
        }
        (ref,) = collect_templates(view, "d.yaml", "dashboard")
        assert ref.variables["config"]["type"] == "markdown"
        assert ref.variables["entity"] == "sensor.y"


class TestTemplateVisibility:
    def test_finds_template_conditions_at_any_depth(self) -> None:
        tmpl = {"condition": "template", "value_template": "{{ true }}"}
        state = {"condition": "state", "entity": "x", "state": "on"}
        view = {
            "badges": [{"type": "entity", "visibility": [tmpl]}],
            "sections": [
                {
                    "visibility": [{"condition": "or", "conditions": [state, tmpl]}],
                    "cards": [
                        {
                            "type": "vertical-stack",
                            "cards": [{"type": "tile", "visibility": [state, tmpl]}],
                        },
                        {
                            "type": "custom:lazy-card",
                            "card": {"type": "grid", "cards": [{"visibility": [tmpl]}]},
                        },
                        {"type": "tile", "visibility": [state]},
                    ],
                }
            ],
        }
        assert find_template_conditions(view) == [
            "badges[0].visibility[0]",
            "sections[0].visibility[0].conditions[1]",
            "sections[0].cards[0].cards[0].visibility[1]",
            "sections[0].cards[1].card.cards[0].visibility[0]",
        ]

    def test_conditional_and_entity_filter_cards(self) -> None:
        tmpl = {"condition": "template", "value_template": "{{ true }}"}
        view = {
            "cards": [
                {"type": "conditional", "conditions": [tmpl], "card": {"type": "tile"}},
                {
                    "type": "entities",
                    "entities": [{"type": "conditional", "conditions": [tmpl], "row": {}}],
                },
                {
                    "type": "entity-filter",
                    "conditions": [tmpl],
                    "entities": [{"entity": "light.x", "conditions": [tmpl]}],
                },
                # Some other card's own `conditions` are its business
                {"type": "custom:other", "conditions": [tmpl]},
            ]
        }
        assert find_template_conditions(view) == [
            "cards[0].conditions[0]",
            "cards[1].entities[0].conditions[0]",
            "cards[2].conditions[0]",
            "cards[2].entities[0].conditions[0]",
        ]

    def test_none_when_clean(self) -> None:
        view = {"cards": [{"type": "tile", "visibility": [{"condition": "state"}]}]}
        assert find_template_conditions(view) == []


class TestConfigEntryHelper:
    def test_valid(self) -> None:
        assert config_entry_helper_errors({"name": "X", "id": "sensor.grid_energy"}) == []
        assert config_entry_helper_errors({"entry_id": "01ABC"}) == []

    def test_missing_name_and_entry_id(self) -> None:
        (error,) = config_entry_helper_errors({"id": "sensor.x", "source": "sensor.y"})
        assert "name" in error

    @pytest.mark.parametrize("bad_id", ["sensor", "Sensor.X", "sensor.x y", 3])
    def test_malformed_id(self, bad_id: Any) -> None:
        (error,) = config_entry_helper_errors({"name": "X", "id": bad_id})
        assert "Malformed 'id'" in error


class TestRenderErrors:
    def test_clean_removes_wrapper_prefix_and_echoed_template(self) -> None:
        raw = (
            '{"message":"Error rendering template: ValueError: Template error: bool got '
            "invalid input '' when rendering template '{{ x\\n | bool }}' but no default was "
            'specified"}'
        )
        assert clean_render_error(raw) == (
            "ValueError: Template error: bool got invalid input '' but no default was specified"
        )

    def test_no_truncation(self) -> None:
        long_name = "a_very_long_variable_name_" * 10
        raw = f"Error rendering template: UndefinedError: '{long_name}' is undefined"
        assert long_name in clean_render_error(raw)

    @pytest.mark.parametrize(
        "message",
        [
            "TemplateAssertionError: No filter named 'nosuch'.",
            "TemplateAssertionError: No test named 'nosuch'.",
            "TemplateNotFound: nope.jinja",
            "TemplateSyntaxError: unexpected '}'",
            "UndefinedError: the template 'people.jinja' (imported on line 1) does not "
            "export the requested name 'nosuch'",
            "TypeError: timestamp_custom() takes from 1 to 5 positional arguments but 7 were given",
            "TypeError: macro() missing 1 required positional argument: 'who'",
            "TypeError: f() got an unexpected keyword argument 'x'",
            "TypeError: macro 'f' takes not more than 1 argument(s)",
            "TypeError: macro 'f' takes no keyword argument 'x'",
        ],
    )
    def test_genuine_errors(self, message: str) -> None:
        assert is_genuine_error(message)

    def test_undefined_name_depends_on_stubs_and_kind(self) -> None:
        message = "UndefinedError: 'trgger' is undefined"
        automation = TemplateRef("a.yaml", "p", "{{ trgger.x }}", {"trigger": {}}, "automation")
        assert is_genuine_error(message, automation)
        script = TemplateRef("s.yaml", "p", "{{ trgger.x }}", {}, "script")
        assert not is_genuine_error(message, script)
        stubbed = TemplateRef("a.yaml", "p", "{{ trgger.x }}", {"trgger": {}}, "automation")
        assert not is_genuine_error(message, stubbed)

    @pytest.mark.parametrize(
        "message",
        [
            "UndefinedError: 'trigger' is undefined",
            "UndefinedError: 'None' has no attribute 'get'",
            "ValueError: Template error: int got invalid input 'None' but no default",
            "TypeError: unsupported operand type(s) for +: 'dict' and 'list'",
            "ZeroDivisionError: division by zero",
        ],
    )
    def test_runtime_failures_are_not_errors(self, message: str) -> None:
        assert not is_genuine_error(message)


HA_GLOBALS = {"states", "now", "is_state", "state_attr", "namespace", "dict", "as_timestamp"}
_PROBE = re.compile(r"'(\w+)': \w+ is defined")


def answer_probe(template: str) -> tuple[bool, str] | None:
    """Answer a `{{ {'n': n is defined, ...} | tojson }}` probe as HA would."""
    if not template.endswith("| tojson }}"):
        return None
    names = _PROBE.findall(template)
    return True, json.dumps({name: name in HA_GLOBALS for name in names})


class _FakeRenderer:
    def __init__(self, results: dict[str, tuple[bool, str]]) -> None:
        self.results = results
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.active = 0
        self.max_active = 0

    async def validate_template(
        self, template: str, variables: dict[str, Any] | None = None
    ) -> tuple[bool, str]:
        probe = answer_probe(template)
        if probe:
            return probe
        self.calls.append((template, variables))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0.001)
        self.active -= 1
        return self.results.get(template, (True, ""))


class TestRenderTemplates:
    def test_classifies_and_passes_variables(self) -> None:
        renderer = _FakeRenderer(
            {
                "{{ x | nosuch }}": (
                    False,
                    '{"message":"Error rendering template: TemplateAssertionError: '
                    "No filter named 'nosuch'.\"}",
                ),
                "{{ x.y.z }}": (
                    False,
                    '{"message":"Error rendering template: UndefinedError: '
                    "'dict object' has no attribute 'y'\"}",
                ),
            }
        )
        refs = [
            TemplateRef("f.yaml", "a", "{{ x | nosuch }}", {"x": 1}),
            TemplateRef("f.yaml", "b", "{{ x.y.z }}", {"x": {}}),
            TemplateRef("f.yaml", "c", "{{ 1 }}"),
        ]
        errors, warnings = asyncio.run(render_templates(renderer, refs))
        assert errors == [("f.yaml:a", "TemplateAssertionError: No filter named 'nosuch'.")]
        assert warnings == [("f.yaml:b", "UndefinedError: 'dict object' has no attribute 'y'")]
        assert ("{{ x | nosuch }}", {"x": 1}) in renderer.calls

    def test_scripts_one_finding_and_called_names_are_errors(self) -> None:
        renderer = _FakeRenderer({})
        refs = [
            TemplateRef("s.yaml", "a", "{{ is_stat('light.x', 'on') }}", {}, "script"),
            TemplateRef("s.yaml", "b", "{{ passed_in.x }}", {}, "script"),
            TemplateRef("s.yaml", "c", "{% if foo is defined %}{{ foo }}{% endif %}", {}, "script"),
            TemplateRef("a.yaml", "d", "{% if foo is defined %}{{ foo }}{% endif %}", {}),
        ]
        errors, warnings = asyncio.run(render_templates(renderer, refs))
        assert [location for location, _ in errors] == ["s.yaml:a"]
        assert "'is_stat' undefined" in errors[0][1]
        assert [location for location, _ in warnings] == ["s.yaml:b"]
        # Neither finding is rendered a second time; the guarded ones are rendered
        assert [ref for ref, _ in renderer.calls] == [refs[2].template, refs[3].template]

    def test_undefined_names_are_errors_except_in_scripts(self) -> None:
        renderer = _FakeRenderer({})
        refs = [
            TemplateRef("a.yaml", "a", "{{ whoo }}", {}, "automation"),
            TemplateRef(
                "a.yaml", "b", "{{ trgger.to_state.state }}", {"trigger": {}}, "automation"
            ),
            TemplateRef("a.yaml", "c", "{{ state_atr('x', 'y') }}", {}, "automation"),
            TemplateRef("d.yaml", "d", "{% if whoo == 'Douwe' %}x{% endif %}", {}, "dashboard"),
            TemplateRef("a.yaml", "e", "{{ states('x') }} {{ trigger.id }}", {"trigger": {}}),
            TemplateRef("s.yaml", "f", "{{ passed_in }}", {}, "script"),
        ]
        errors, warnings = asyncio.run(render_templates(renderer, refs))
        assert [location for location, _ in errors] == [
            "a.yaml:a",
            "a.yaml:b",
            "a.yaml:c",
            "d.yaml:d",
        ]
        assert "'trgger' undefined" in errors[1][1]
        assert [location for location, _ in warnings] == ["s.yaml:f"]
        # Templates with an unknown name aren't rendered as well (one finding per bug)
        rendered = [template for template, _ in renderer.calls]
        assert rendered == ["{{ states('x') }} {{ trigger.id }}"]

    def test_renders_in_parallel_with_a_limit(self) -> None:
        renderer = _FakeRenderer({})
        refs = [TemplateRef("f.yaml", str(i), f"{{{{ {i} }}}}") for i in range(40)]
        asyncio.run(render_templates(renderer, refs, concurrency=8))
        assert len(renderer.calls) == 40
        assert 1 < renderer.max_active <= 8


# --- The command ------------------------------------------------------------------------


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_yaml(data) if not isinstance(data, str) else data)


@pytest.fixture
def in_sync_dir(
    temp_sync_dir: Path, sync_config: MockSyncConfig, monkeypatch: pytest.MonkeyPatch
) -> Path:
    monkeypatch.chdir(temp_sync_dir)
    monkeypatch.setattr("ha_sync.cli.get_config", lambda: sync_config)
    return temp_sync_dir


class TestValidateCommand:
    def test_config_entry_helper_yaml_error(self, in_sync_dir: Path) -> None:
        _write(in_sync_dir / "helpers/utility_meter/daily.yaml", "name: [unclosed\n")
        result = runner.invoke(app, ["validate", "helpers/"])
        assert result.exit_code == 1, result.output
        assert "daily.yaml" in result.output
        assert "Checked 1 files" in result.output

    @pytest.mark.parametrize(
        "domain", ["utility_meter", "generic_thermostat", "switch_as_x", "tod", "some_new_domain"]
    )
    def test_config_entry_helper_dirs_are_checked(self, in_sync_dir: Path, domain: str) -> None:
        _write(in_sync_dir / f"helpers/{domain}/x.yaml", ["not", "a", "mapping"])
        result = runner.invoke(app, ["validate", "helpers/"])
        assert result.exit_code == 1, result.output
        assert "Root must be a dictionary" in result.output

    def test_config_entry_helper_by_path(self, in_sync_dir: Path) -> None:
        _write(in_sync_dir / "helpers/tod/night.yaml", {"id": "night", "after_time": "20:00"})
        result = runner.invoke(app, ["validate", "helpers/tod/"])
        assert result.exit_code == 1, result.output
        assert "Malformed 'id'" in result.output
        assert "name" in result.output

    def test_valid_config_entry_helper(self, in_sync_dir: Path) -> None:
        _write(
            in_sync_dir / "helpers/tod/night.yaml",
            {"entry_id": "01X", "id": "binary_sensor.night", "name": "Night"},
        )
        result = runner.invoke(app, ["validate", "helpers/"])
        assert result.exit_code == 0, result.output
        assert "Checked 1 files" in result.output

    def test_each_path_filters_on_its_own(self, in_sync_dir: Path) -> None:
        _write(in_sync_dir / "helpers/utility_meter/daily.yaml", "name: [unclosed\n")
        for name in ("a", "b"):
            _write(in_sync_dir / f"automations/{name}.yaml", {"id": name, "alias": name})
        result = runner.invoke(app, ["validate", "helpers/", "automations/a.yaml"])
        assert result.exit_code == 1, result.output
        assert "daily.yaml" in result.output
        assert "Checked 2 files" in result.output

    @pytest.mark.parametrize(
        "path", ["automations/nonexist.yaml", "helpers/nonexist/", "dashboards/nope/"]
    )
    def test_path_matching_nothing_fails(self, in_sync_dir: Path, path: str) -> None:
        _write(in_sync_dir / "automations/a.yaml", {"id": "a", "alias": "a"})
        result = runner.invoke(app, ["validate", path])
        assert result.exit_code == 1, result.output
        assert "No files to validate at this path" in result.output

    def test_existing_empty_dir_is_not_an_error(self, in_sync_dir: Path) -> None:
        (in_sync_dir / "helpers/utility_meter").mkdir(parents=True)
        result = runner.invoke(app, ["validate", "helpers/utility_meter/"])
        assert result.exit_code == 0, result.output
        assert "no files" in result.output

    def test_dot_with_a_missing_path(self, in_sync_dir: Path) -> None:
        _write(in_sync_dir / "automations/a.yaml", {"id": "a", "alias": "a"})
        result = runner.invoke(app, ["validate", ".", "automations/nope.yaml"])
        assert result.exit_code == 1, result.output
        assert "automations/nope.yaml: No files to validate at this path" in result.output
        assert "Checked 1 files" in result.output

    def test_no_warnings_hides_them(self, in_sync_dir: Path) -> None:
        _write(in_sync_dir / "automations/a.yaml", "")
        result = runner.invoke(app, ["validate", "automations/"])
        assert result.exit_code == 0, result.output
        assert "Empty file" in result.output
        result = runner.invoke(app, ["validate", "automations/", "--no-warnings"])
        assert result.exit_code == 0, result.output
        assert "Empty file" not in result.output
        assert "1 warning(s) (hidden)" in result.output

    def test_warnings_before_errors(self, in_sync_dir: Path) -> None:
        _write(in_sync_dir / "automations/a.yaml", "")
        _write(in_sync_dir / "automations/b.yaml", {"id": "b"})
        result = runner.invoke(app, ["validate", "automations/"])
        assert result.exit_code == 1, result.output
        out = result.output
        assert (
            out.index("Empty file")
            < out.index("Missing required field")
            < out.index("1 error(s), 1 warning(s)")
        )

    def test_template_visibility_on_dashboard(self, in_sync_dir: Path) -> None:
        _write(
            in_sync_dir / "dashboards/home/00_main.yaml",
            {
                "position": 0,
                "cards": [
                    {
                        "type": "custom:lazy-card",
                        "card": {
                            "type": "tile",
                            "visibility": [{"condition": "template", "value_template": "x"}],
                        },
                    }
                ],
            },
        )
        result = runner.invoke(app, ["validate", "dashboards/"], env={"COLUMNS": "500"})
        assert result.exit_code == 1, result.output
        assert "cards[0].card.visibility[0]" in result.output
        assert "condition: template" in result.output

    def test_local_syntax_error_without_ha(self, in_sync_dir: Path) -> None:
        _write(
            in_sync_dir / "automations/a.yaml",
            {"id": "a", "alias": "A", "actions": [{"data": {"m": "{{ (1 }}"}}]},
        )
        result = runner.invoke(app, ["validate", "automations/"], env={"COLUMNS": "500"})
        assert result.exit_code == 1, result.output
        assert "actions[0].data.m" in result.output

    def test_diff_only_with_no_changes_renders_nothing(self, in_sync_dir: Path) -> None:
        _write(
            in_sync_dir / "automations/a.yaml",
            {"id": "a", "alias": "A", "actions": [{"data": {"m": "{{ trigger.id }}"}}]},
        )
        with (
            patch("ha_sync.cli._get_diff_items", new_callable=AsyncMock, return_value=[]),
            patch("ha_sync.cli._validate_templates", new_callable=AsyncMock) as render,
        ):
            result = runner.invoke(app, ["validate", "automations/", "-t"])
        assert result.exit_code == 0, result.output
        render.assert_not_called()
        assert "No changed files" in result.output

    def test_diff_only_renders_changed_files(self, in_sync_dir: Path) -> None:
        for name in ("a", "b"):
            _write(
                in_sync_dir / f"automations/{name}.yaml",
                {"id": name, "alias": name, "actions": [{"data": {"m": "{{ 1 }}"}}]},
            )
        changed = DiffItem(entity_id="a", status="modified", file_path="automations/a.yaml")
        with (
            patch("ha_sync.cli._get_diff_items", new_callable=AsyncMock, return_value=[changed]),
            patch(
                "ha_sync.cli._validate_templates", new_callable=AsyncMock, return_value=([], [])
            ) as render,
        ):
            result = runner.invoke(app, ["validate", "automations/", "-t"])
        assert result.exit_code == 0, result.output
        (refs,) = [call.args[1] for call in render.call_args_list]
        assert [ref.file for ref in refs] == ["automations/a.yaml"]

    def test_runtime_failures_warn_genuine_errors_fail(self, in_sync_dir: Path) -> None:
        _write(
            in_sync_dir / "automations/a.yaml",
            {
                "id": "a",
                "alias": "A",
                "actions": [{"data": {"m": "{{ trigger.y.z }}", "n": "{{ 1 | nosuch }}"}}],
            },
        )
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)

        async def validate_template(
            template: str, variables: dict[str, Any] | None = None
        ) -> tuple[bool, str]:
            if probe := answer_probe(template):
                return probe
            if "nosuch" in template:
                return False, "TemplateAssertionError: No filter named 'nosuch'."
            return False, "UndefinedError: 'dict object' has no attribute 'y'"

        client.validate_template = validate_template
        with patch("ha_sync.cli.HAClient", return_value=client):
            result = runner.invoke(
                app, ["validate", "automations/", "-t", "-a"], env={"COLUMNS": "500"}
            )
        assert result.exit_code == 1, result.output
        assert "1 error(s)" in result.output
        assert "1 warning(s)" in result.output
        assert "No filter named 'nosuch'" in result.output

        # Only the warning left: exit 0
        _write(
            in_sync_dir / "automations/a.yaml",
            {"id": "a", "alias": "A", "actions": [{"data": {"m": "{{ trigger.y.z }}"}}]},
        )
        with patch("ha_sync.cli.HAClient", return_value=client):
            result = runner.invoke(app, ["validate", "automations/", "-t", "-a"])
        assert result.exit_code == 0, result.output
        assert "1 warning(s)" in result.output
