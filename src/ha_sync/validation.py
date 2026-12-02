"""Checks behind `ha-sync validate`.

Templates are checked in two steps:

1. Syntax, locally, with a plain Jinja2 environment. This only *parses*, so Home
   Assistant's own filters, tests and globals don't need to be known here (Jinja
   resolves those when compiling, not when parsing). A syntax error is always an error.
2. Optionally, a render against Home Assistant with stub values for the variables the
   template would have when HA renders it (`trigger`, `this`, `repeat`, `wait`, the
   `variables:` defined before it in the same automation or script, a script's `fields`,
   and on dashboards the card's `entity`, `config` and the viewing `user`). Stubs have
   no real values, so a runtime failure (an undefined attribute, `int got invalid
   input`) says nothing about the template and is only a warning. What HA rejects
   regardless of values (an unknown filter or test, a missing import) is an error.
"""

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import jinja2

# Home Assistant enables these extensions; `do` is harmless to accept as well.
_ENV = jinja2.Environment(extensions=["jinja2.ext.loopcontrols", "jinja2.ext.do"])

DEFAULT_CONCURRENCY = 8

Kind = Literal["automation", "script", "scene", "dashboard", "helper"]


@dataclass
class TemplateRef:
    """A template found in a file, with the stub variables it renders with."""

    file: str
    path: str
    template: str
    variables: dict[str, Any] = field(default_factory=dict)

    @property
    def location(self) -> str:
        return f"{self.file}:{self.path}"


def is_template(value: str) -> bool:
    return "{{" in value or "{%" in value


def template_syntax_error(template: str) -> str | None:
    """Return a description of the template's syntax error, or None if it parses."""
    try:
        _ENV.parse(template)
    except jinja2.TemplateSyntaxError as e:
        return f"Template syntax error (line {e.lineno}): {e.message}"
    return None


# --- Stub variables -------------------------------------------------------------------

_EPOCH = "1970-01-01T00:00:00+00:00"

_STATE_STUB: dict[str, Any] = {
    "entity_id": "",
    "domain": "",
    "object_id": "",
    "name": "",
    "state": "",
    "attributes": {},
    "last_changed": _EPOCH,
    "last_updated": _EPOCH,
    "last_reported": _EPOCH,
    "context": {"id": "", "user_id": None, "parent_id": None},
}

_SCRIPT_STUBS: dict[str, Any] = {
    "this": _STATE_STUB,
    "context": {"id": "", "user_id": None, "parent_id": None},
    "repeat": {"index": 1, "first": True, "last": False, "item": None},
    "wait": {"trigger": None, "remaining": None, "completed": False},
}

_TRIGGER_STUB: dict[str, Any] = {
    "platform": "",
    "id": "",
    "idx": "0",
    "alias": None,
    "entity_id": "",
    "from_state": _STATE_STUB,
    "to_state": _STATE_STUB,
    "for": None,
    "event": {"event_type": "", "data": {}, "context": {}},
    "payload": "",
    "payload_json": {},
    "topic": "",
    "json": {},
    "query": {},
    "data": {},
    "description": "",
}

_DASHBOARD_STUBS: dict[str, Any] = {
    "user": "",
    "browser": "",
    "hash": "",
    "panel": {},
}


def _contains_template(value: Any) -> bool:
    if isinstance(value, str):
        return is_template(value)
    if isinstance(value, dict):
        return any(_contains_template(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_template(v) for v in value)
    return False


def _stub_value(value: Any) -> Any:
    """What a variable is stubbed with: a constant as itself, a template as `{}`.

    An empty dict gets furthest through typical templates (`x.get(...)`, `x.attr`
    giving undefined rather than failing), so fewer stub-only warnings.
    """
    if _contains_template(value):
        return {}
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return None
    return value


def _define(scope: dict[str, Any], variables: Any) -> None:
    if isinstance(variables, dict):
        for name, value in variables.items():
            scope[str(name)] = _stub_value(value)


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


# --- Collecting templates ---------------------------------------------------------------


@dataclass
class _Collector:
    file: str
    refs: list[TemplateRef] = field(default_factory=list)

    def add(self, path: str, template: str, variables: dict[str, Any]) -> None:
        self.refs.append(TemplateRef(self.file, path, template, dict(variables)))


def _join(path: str, key: Any) -> str:
    return f"{path}.{key}" if path else str(key)


def _walk_script(value: Any, path: str, scope: dict[str, Any], out: _Collector) -> None:
    """Walk automation/script config in document order.

    A `variables:` block defines its names for everything after it (and each entry for
    the entries after it in the same block), and `response_variable` names the response
    for what follows. Branch scoping is not modelled: a name defined earlier anywhere in
    the file counts as defined, which can hide a use outside its branch but never
    invents an error.
    """
    if isinstance(value, str):
        if is_template(value):
            out.add(path, value, scope)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _walk_script(item, f"{path}[{i}]", scope, out)
    elif isinstance(value, dict):
        for key, item in value.items():
            item_path = _join(path, key)
            if key in ("variables", "trigger_variables") and isinstance(item, dict):
                for name, var_value in item.items():
                    _walk_script(var_value, _join(item_path, name), scope, out)
                    scope[str(name)] = _stub_value(var_value)
            elif key == "repeat" and isinstance(item, dict):
                # In a for_each over a list written out, `repeat.item` is one of them
                inner = dict(scope)
                items = item.get("for_each")
                if isinstance(items, list) and items:
                    inner["repeat"] = dict(_SCRIPT_STUBS["repeat"], item=_stub_value(items[0]))
                _walk_script(item, item_path, inner, out)
                scope.update((k, v) for k, v in inner.items() if k != "repeat")
            else:
                _walk_script(item, item_path, scope, out)
            if key == "response_variable" and isinstance(item, str):
                scope[item] = {}


def _collect_script_like(data: dict[str, Any], out: _Collector, kind: Kind) -> None:
    scope: dict[str, Any] = dict(_SCRIPT_STUBS)
    if kind == "automation":
        trigger = dict(_TRIGGER_STUB)
        triggers = data.get("triggers", data.get("trigger"))
        if isinstance(triggers, dict):
            triggers = [triggers]
        if isinstance(triggers, list):
            for t in triggers:
                if isinstance(t, dict) and isinstance(t.get("id"), str):
                    trigger["id"] = t["id"]
                    break
        scope["trigger"] = trigger
        # Automation-level and trigger-level variables exist before any action runs,
        # wherever they sit in the file.
        _define(scope, data.get("trigger_variables"))
        if isinstance(triggers, list):
            for t in triggers:
                if isinstance(t, dict):
                    _define(scope, t.get("variables"))
        _define(scope, data.get("variables"))
    elif kind == "script":
        fields = data.get("fields")
        if isinstance(fields, dict):
            for name, spec in fields.items():
                default = spec.get("default") if isinstance(spec, dict) else None
                scope[str(name)] = _stub_value(default)
        _define(scope, data.get("variables"))
    _walk_script(data, "", scope, out)


def _card_scope(card: dict[str, Any]) -> dict[str, Any]:
    scope = dict(_DASHBOARD_STUBS)
    scope["config"] = _json_safe(card)
    entity = card.get("entity")
    scope["entity"] = entity if isinstance(entity, str) else ""
    return scope


def _walk_dashboard(value: Any, path: str, scope: dict[str, Any], out: _Collector) -> None:
    if isinstance(value, str):
        if is_template(value):
            out.add(path, value, scope)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _walk_dashboard(item, f"{path}[{i}]", scope, out)
    elif isinstance(value, dict):
        # The nearest enclosing card (anything with a `type`) is the template's `config`.
        if "type" in value:
            scope = _card_scope(value)
        for key, item in value.items():
            _walk_dashboard(item, _join(path, key), scope, out)


def collect_templates(data: dict[str, Any], file: str, kind: Kind) -> list[TemplateRef]:
    """Find every template in a file, with the stub variables it would render with."""
    out = _Collector(file)
    if kind in ("automation", "script"):
        _collect_script_like(data, out, kind)
    elif kind == "dashboard":
        _walk_dashboard(data, "", dict(_DASHBOARD_STUBS, config={}, entity=""), out)
    else:
        # Helpers and scenes: `this`, and template switches' turn_on/turn_off are scripts
        _walk_script(data, "", dict(_SCRIPT_STUBS), out)
    return out.refs


# --- Dashboard checks ---------------------------------------------------------------------


def _template_conditions(conditions: Any, path: str) -> list[str]:
    found: list[str] = []
    if isinstance(conditions, dict):
        conditions = [conditions]
    if not isinstance(conditions, list):
        return found
    for i, cond in enumerate(conditions):
        cond_path = f"{path}[{i}]"
        if not isinstance(cond, dict):
            continue
        if cond.get("condition") == "template":
            found.append(cond_path)
        # and / or / not nest their own list
        if "conditions" in cond:
            found.extend(_template_conditions(cond["conditions"], f"{cond_path}.conditions"))
    return found


def find_template_visibility(data: Any, path: str = "") -> list[str]:
    """Paths of `condition: template` inside any `visibility` in a dashboard view.

    The frontend can't evaluate those: the view crashes and shows blank.
    """
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            value_path = _join(path, key)
            if key == "visibility":
                found.extend(_template_conditions(value, value_path))
            found.extend(find_template_visibility(value, value_path))
    elif isinstance(data, list):
        for i, item in enumerate(data):
            found.extend(find_template_visibility(item, f"{path}[{i}]"))
    return found


# --- Config entry helpers -----------------------------------------------------------------

_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


def config_entry_helper_errors(data: dict[str, Any]) -> list[str]:
    """Errors in a config entry helper file (helpers/<domain>/*.yaml)."""
    errors: list[str] = []
    if "name" not in data and "entry_id" not in data:
        errors.append("Missing required field: 'name' (or 'entry_id')")
    entity_id = data.get("id")
    if entity_id is not None and (
        not isinstance(entity_id, str) or not _ENTITY_ID.match(entity_id)
    ):
        errors.append(f"Malformed 'id': {entity_id!r} (expected an entity id like sensor.name)")
    return errors


# --- Rendering against Home Assistant ----------------------------------------------------

# Failures HA reports whatever the variables hold: the template itself is wrong.
_GENUINE_ERRORS = (
    "TemplateSyntaxError",
    "TemplateAssertionError",  # unknown filter or test
    "TemplateNotFound",  # {% import %} / {% from %} of a missing file
    "does not export the requested name",  # missing macro in an imported file
    "SecurityError",
)

_PREFIX = "Error rendering template: "
# HA's filter errors repeat the whole template; the location already says which.
_ECHOED_TEMPLATE = re.compile(r" when rendering template '.*?' but", re.DOTALL)


def clean_render_error(message: str) -> str:
    """HA's render error, without the JSON wrapper, prefix or echoed template."""
    try:
        data = json.loads(message)
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            message = data["message"]
    except ValueError:
        pass
    if message.startswith(_PREFIX):
        message = message[len(_PREFIX) :]
    message = _ECHOED_TEMPLATE.sub(" but", message)
    return " ".join(message.split())


def is_genuine_error(message: str) -> bool:
    return any(marker in message for marker in _GENUINE_ERRORS)


class _Renderer(Protocol):
    async def validate_template(
        self, template: str, variables: dict[str, Any] | None = None
    ) -> tuple[bool, str]: ...


async def render_templates(
    client: _Renderer,
    refs: list[TemplateRef],
    concurrency: int = DEFAULT_CONCURRENCY,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Render templates against HA with their stubs.

    Returns (errors, warnings) as (location, message), in the order of `refs`.
    """
    semaphore = asyncio.Semaphore(concurrency)

    async def render(ref: TemplateRef) -> tuple[bool, str]:
        async with semaphore:
            return await client.validate_template(ref.template, ref.variables)

    results = await asyncio.gather(*(render(ref) for ref in refs))
    errors: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []
    for ref, (ok, result) in zip(refs, results, strict=True):
        if ok:
            continue
        message = clean_render_error(result)
        if is_genuine_error(message):
            errors.append((ref.location, message))
        else:
            warnings.append((ref.location, message))
    return errors, warnings
