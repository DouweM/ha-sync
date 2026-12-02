"""Checks behind `ha-sync validate`.

Templates are checked in two steps:

1. Syntax, locally, with a plain Jinja2 environment. This only *parses*, so Home
   Assistant's own filters, tests and globals don't need to be known here (Jinja
   resolves those when compiling, not when parsing). A syntax error is always an error.
2. Optionally, against Home Assistant:
   - Every name a template reads (from its parsed AST, less what it binds itself) must
     be a variable it has there or something HA defines (`states`, `now`, ...). HA's
     template API is not strict, so `{{ whoo }}` would otherwise render as nothing.
     A name nobody defines is an error; in a script it may be passed by the caller,
     so there it is a warning.
   - A render with stub values for the variables the template would have when HA
     renders it (`trigger`, `this`, `repeat`, `wait`, the `variables:` defined before
     it in the same automation or script, a script's `fields`, and on dashboards the
     card's `entity`, `config` and the viewing `user`). Stubs have no real values, so a
     runtime failure (an undefined attribute, `int got invalid input`) says nothing
     about the template and is only a warning. What HA rejects regardless of values (an
     unknown filter or test, a missing import, a wrong number of arguments) is an error.
"""

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import jinja2
from jinja2 import nodes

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
    kind: Kind = "helper"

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


# Names Jinja itself provides inside a template
_JINJA_NAMES = {"loop", "caller", "varargs", "kwargs", "self", "super"}


def _names(template: str) -> tuple[set[str], set[str]]:
    """(loaded, called): names a template reads, and those of them it calls.

    Leaves out names it binds itself (set, for, macro, import) and names it tests with
    `is defined` / `is undefined` anywhere (it is ready for them to be missing). Scoping
    is not modelled: a name bound or tested anywhere in the template counts everywhere.
    (`jinja2.meta.find_undeclared_variables` would compile, which fails on HA's filters.)
    """
    ast = _ENV.parse(template)
    loaded: set[str] = set()
    bound: set[str] = set(_JINJA_NAMES)
    for name in ast.find_all(nodes.Name):
        (loaded if name.ctx == "load" else bound).add(name.name)
    for test in ast.find_all(nodes.Test):
        if test.name in ("defined", "undefined") and isinstance(test.node, nodes.Name):
            bound.add(test.node.name)
    for imp in ast.find_all(nodes.FromImport):
        for imported in imp.names:
            bound.add(imported[1] if isinstance(imported, tuple) else imported)
    for imp in ast.find_all(nodes.Import):
        bound.add(imp.target)
    for macro in ast.find_all(nodes.Macro):
        bound.add(macro.name)
    called = {
        call.node.name for call in ast.find_all(nodes.Call) if isinstance(call.node, nodes.Name)
    }
    loaded -= bound
    return loaded, called & loaded


def loaded_names(template: str) -> set[str]:
    """Names a template reads that it neither binds nor guards with `is defined`."""
    return _names(template)[0]


# --- Stub variables -------------------------------------------------------------------

_EPOCH = "1970-01-01T00:00:00+00:00"

_STATE_STUB: dict[str, Any] = {
    "entity_id": "",
    "domain": "",
    "object_id": "",
    "name": "",
    "state": "",
    # Attributes templates commonly read straight off `this` or a trigger's state
    "attributes": {
        "friendly_name": "",
        "id": "",
        "last_triggered": None,
        "current": 0,
        "entity_id": [],
    },
    "last_triggered": None,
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
    kind: Kind
    refs: list[TemplateRef] = field(default_factory=list)

    def add(self, path: str, template: str, variables: dict[str, Any]) -> None:
        self.refs.append(TemplateRef(self.file, path, template, dict(variables), self.kind))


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
    out = _Collector(file, kind)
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


# Cards whose own `conditions` are frontend conditions
_CONDITION_CARDS = {"conditional", "entity-filter"}


def find_template_conditions(data: Any, path: str = "") -> list[str]:
    """Paths of `condition: template` where the dashboard frontend evaluates conditions.

    That is any `visibility` (cards, badges, sections), a conditional card or row's
    `conditions`, and an entity-filter card's `conditions` (its own and per entity).
    The frontend has no template condition: in `visibility` the view crashes and shows
    blank.
    """
    found: list[str] = []
    if isinstance(data, dict):
        card_type = data.get("type")
        for key, value in data.items():
            value_path = _join(path, key)
            if key == "visibility" or (key == "conditions" and card_type in _CONDITION_CARDS):
                found.extend(_template_conditions(value, value_path))
                continue
            if key == "entities" and card_type == "entity-filter" and isinstance(value, list):
                for i, entity in enumerate(value):
                    if isinstance(entity, dict) and "conditions" in entity:
                        found.extend(
                            _template_conditions(
                                entity["conditions"], f"{value_path}[{i}].conditions"
                            )
                        )
            found.extend(find_template_conditions(value, value_path))
    elif isinstance(data, list):
        for i, item in enumerate(data):
            found.extend(find_template_conditions(item, f"{path}[{i}]"))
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
# Calling a macro or function with the wrong arguments
_ARGUMENT_ERROR = re.compile(
    r"takes .*positional arguments? but \d+ (?:were|was) given"
    r"|missing \d+ required (?:positional|keyword-only) arguments?"
    r"|got an unexpected keyword argument"
    r"|got multiple values for (?:keyword )?argument"
    # Jinja's own wording for macros
    r"|takes not more than \d+ argument"
    r"|takes no keyword argument"
)
_UNDEFINED_NAME = re.compile(r"UndefinedError: '([A-Za-z_][A-Za-z0-9_]*)' is undefined")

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


def is_genuine_error(message: str, ref: TemplateRef | None = None) -> bool:
    """Whether HA's render error is the template's fault rather than the stubs'."""
    if any(marker in message for marker in _GENUINE_ERRORS) or _ARGUMENT_ERROR.search(message):
        return True
    # A bare name HA couldn't resolve, which isn't one we stubbed (stubs are dicts, so a
    # stub's missing attribute reads "'dict object' has no attribute", not this)
    undefined = _UNDEFINED_NAME.search(message)
    return bool(
        undefined
        and ref is not None
        and ref.kind != "script"
        and undefined.group(1) not in ref.variables
    )


class _Renderer(Protocol):
    async def validate_template(
        self, template: str, variables: dict[str, Any] | None = None
    ) -> tuple[bool, str]: ...


_NAMES_PER_QUERY = 200


async def names_known_to_ha(client: _Renderer, names: set[str]) -> set[str] | None:
    """Which of these names HA defines as globals, asking in a few renders.

    None if HA couldn't be asked.
    """
    known: set[str] = set()
    ordered = sorted(names)
    for start in range(0, len(ordered), _NAMES_PER_QUERY):
        chunk = ordered[start : start + _NAMES_PER_QUERY]
        probe = ", ".join(f"'{name}': {name} is defined" for name in chunk)
        ok, result = await client.validate_template(f"{{{{ {{{probe}}} | tojson }}}}")
        if not ok:
            return None
        try:
            answers = json.loads(result)
        except ValueError:
            return None
        known |= {name for name, defined in answers.items() if defined}
    return known


async def render_templates(
    client: _Renderer,
    refs: list[TemplateRef],
    concurrency: int = DEFAULT_CONCURRENCY,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Check the names each template reads, then render it against HA with its stubs.

    Returns (errors, warnings) as (location, message), in the order of `refs`.
    """
    errors: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []

    candidates = set().union(*(loaded_names(r.template) - r.variables.keys() for r in refs))
    known = await names_known_to_ha(client, candidates) if candidates else set()
    if known is None:
        warnings.append(("(names)", "Could not ask Home Assistant which names it defines"))
        known = candidates

    to_render: list[TemplateRef] = []
    for ref in refs:
        loaded, called = _names(ref.template)
        undefined = sorted(loaded - ref.variables.keys() - known)
        if not undefined:
            to_render.append(ref)
            continue
        # One finding per bug: a template with an undefined name isn't rendered as well
        listed = ", ".join(f"'{name}'" for name in undefined)
        # A script's caller can pass variables it doesn't declare in `fields`, but
        # not functions: a called name nobody defines is a typo there too
        if ref.kind == "script" and not called.intersection(undefined):
            warnings.append(
                (
                    ref.location,
                    f"{listed} undefined: not a field or variable here, nor "
                    "anything Home Assistant defines (unless the caller passes it)",
                )
            )
        else:
            errors.append(
                (
                    ref.location,
                    f"{listed} undefined: not a variable here, nor anything Home Assistant defines",
                )
            )

    semaphore = asyncio.Semaphore(concurrency)

    async def render(ref: TemplateRef) -> tuple[bool, str]:
        async with semaphore:
            return await client.validate_template(ref.template, ref.variables)

    results = await asyncio.gather(*(render(ref) for ref in to_render))
    for ref, (ok, result) in zip(to_render, results, strict=True):
        if ok:
            continue
        message = clean_render_error(result)
        if is_genuine_error(message, ref):
            errors.append((ref.location, message))
        else:
            warnings.append((ref.location, message))

    order = {ref.location: i for i, ref in enumerate(refs)}
    errors.sort(key=lambda e: order.get(e[0], -1))
    warnings.sort(key=lambda w: order.get(w[0], -1))
    return errors, warnings
