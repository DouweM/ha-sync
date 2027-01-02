"""Home Assistant WebSocket and HTTP client."""

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import Any

import aiohttp
import httpx
import logfire
from rich.console import Console

# The CLI only turns a ClickException into a clean message and exit 1 when it is
# the class Typer itself catches. Typer 0.26 vendors Click as `typer._click` and
# no longer depends on Click, so `import click` fails on a fresh install, and
# Click's own class would not be caught anyway.
from typer._click.exceptions import ClickException

console = Console()

# How many reads run at once. HA answers each REST read in tens of
# milliseconds, so a sync spends its time waiting; a handful in flight cuts a
# full diff several-fold without leaning on HA.
READ_CONCURRENCY = 8

# Pauses between attempts at a read that failed in a way worth retrying (a
# dropped connection, a timeout, a 502/503/504 from a proxy or a restarting HA).
RETRY_DELAYS: tuple[float, ...] = (0.5, 1.5)
TRANSIENT_STATUS = {502, 503, 504}

# Most steps an options flow is followed through, reading or writing.
MAX_FLOW_STEPS = 10

# WebSocket commands that change something (by suffix), after which cached
# config entries and entity registry are re-read. Services count too (reloads).
WRITE_COMMANDS = ("/create", "/update", "/delete", "/save", "/remove")


class AuthenticationFailed(Exception):
    """Authentication failed."""


class ConnectionFailed(Exception):
    """Connection failed."""


class NotConnected(Exception):
    """Not connected to Home Assistant."""


__all__ = [
    "AuthenticationFailed",
    "ConnectionFailed",
    "HAAPIError",
    "HAClient",
    "NotConnected",
    "RemoteReadError",
]


class HAAPIError(Exception):
    """Home Assistant API error with response details."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.status_code = response.status_code
        # Try to extract HA's error message from JSON response
        try:
            data = response.json()
            self.ha_message = data.get("message", response.text)
        except Exception:
            self.ha_message = response.text
        super().__init__(self.ha_message)


class RemoteReadError(ClickException):
    """Reading something from Home Assistant failed, so the remote side is incomplete.

    Acting on a partial remote is what makes a read failure dangerous: an entry
    that could not be read looks deleted in HA (so a three-way pull deletes the
    local file) or looks new locally (so a push creates a duplicate). Raising
    this stops the command instead. It is a ClickException, so the CLI prints
    the message and exits non-zero without a traceback.
    """

    def __init__(self, what: str, failures: list[tuple[str, BaseException]]) -> None:
        self.failures = failures
        lines = [f"Could not read {len(failures)} {what} from Home Assistant:"]
        lines += [f"  {key}: {_describe(error)}" for key, error in failures]
        # True wherever it's raised: a push that read again after pushing
        # other kinds has changed those, but never these.
        lines.append(
            f"Stopped here: these {what} were not changed, and nothing after this "
            "was done (anything reported above as done was). Try again; if it "
            "persists, check HA's log."
        )
        super().__init__("\n".join(lines))


def _describe(error: BaseException) -> str:
    text = str(error) or type(error).__name__
    if isinstance(error, HAAPIError):
        return f"HTTP {error.status_code}: {text}"
    return text


def is_transient(error: BaseException) -> bool:
    """Whether a failed request is worth retrying."""
    if isinstance(error, httpx.TransportError | ConnectionFailed):
        return True
    return isinstance(error, HAAPIError) and error.status_code in TRANSIENT_STATUS


async def with_retry[T](read: Callable[[], Awaitable[T]]) -> T:
    """Run a read, retrying briefly when it fails transiently (see is_transient)."""
    for delay in RETRY_DELAYS:
        try:
            return await read()
        except Exception as e:
            if not is_transient(e):
                raise
            logfire.warning("Transient read failure, retrying: {error}", error=str(e))
        await asyncio.sleep(delay)
    return await read()


async def gather_limited[T, R](
    fn: Callable[[T], Awaitable[R]],
    items: Iterable[T],
    limit: int = READ_CONCURRENCY,
) -> list[R | BaseException]:
    """Run fn over items, at most `limit` at a time, results in item order.

    Failures are returned in place of results (like gather's
    return_exceptions), so the caller can report all of them at once.
    """
    semaphore = asyncio.Semaphore(limit)

    async def one(item: T) -> R:
        async with semaphore:
            return await fn(item)

    return list(await asyncio.gather(*(one(item) for item in items), return_exceptions=True))


async def read_all[K, R](
    what: str, read: Callable[[K], Awaitable[R]], keys: Iterable[K]
) -> list[tuple[K, R]]:
    """Read every key concurrently, with retries; RemoteReadError if any failed.

    Args:
        what: What is being read, for the error ("automation config(s)").
    """
    keys = list(keys)
    results = await gather_limited(lambda key: with_retry(lambda: read(key)), keys)
    failures: list[tuple[str, BaseException]] = []
    found: list[tuple[K, R]] = []
    for key, value in zip(keys, results, strict=True):
        if isinstance(value, BaseException):
            if not isinstance(value, Exception):
                raise value  # KeyboardInterrupt, cancellation: not a read failure
            failures.append((str(key), value))
        else:
            found.append((key, value))
    if failures:
        raise RemoteReadError(what, failures)
    return found


def schema_values(schema: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The current value of every field in a flow step's data_schema, flattened.

    An options flow shows the entry's current options as each field's
    suggested_value. Fields inside a section (type "expandable") are flattened
    into the same dict, which is how ha-sync has always stored them.
    """
    values: dict[str, Any] = {}
    for field in schema or []:
        name = field.get("name")
        if name and "description" in field:
            suggested = (field.get("description") or {}).get("suggested_value")
            if suggested is not None:
                values[name] = suggested
        if field.get("type") == "expandable":
            values.update(schema_values(field.get("schema")))
    return values


def shape_for_schema(schema: list[dict[str, Any]] | None, values: dict[str, Any]) -> dict[str, Any]:
    """Pick a step's own fields out of flat values, nesting section fields as HA expects."""
    data: dict[str, Any] = {}
    for field in schema or []:
        name = field.get("name")
        if not name:
            continue
        if field.get("type") == "expandable":
            section = shape_for_schema(field.get("schema"), values)
            if section:
                data[name] = section
        elif name in values:
            data[name] = values[name]
    return data


async def read_config_entry_helpers(
    client: "HAClient", domain: str, entry_ids: set[str] | None = None
) -> list[dict[str, Any]]:
    """Read the options of every config entry of a helper domain.

    Each entry is read through its options flow (see get_config_entry_options),
    concurrently, with transient failures retried. An entry that still fails
    raises RemoteReadError rather than being left out: a helper missing from
    the result reads as deleted in HA, or as new locally.

    Entries HA says have no options flow (`supports_options: false`) can never
    be read this way; they are left out with a warning.

    Args:
        entry_ids: Only read these entries (None reads them all).
    """
    entries = await client.get_config_entries(domain)
    if entry_ids is not None:
        entries = [e for e in entries if e.get("entry_id") in entry_ids]

    readable: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("supports_options") is False:
            logfire.warning(
                "Config entry {entry_id} ({domain}) has no options flow; skipped",
                entry_id=entry.get("entry_id"),
                domain=domain,
            )
            console.print(
                f"  [yellow]Warning:[/yellow] {domain} entry '{entry.get('title')}' "
                f"({entry.get('entry_id')}) has no options flow to read it through; skipped"
            )
            continue
        readable.append(entry)

    async def read(entry_id: str) -> dict[str, Any]:
        return await client.get_config_entry_options(entry_id)

    titles = {e["entry_id"]: e.get("title", "") for e in readable}
    results = await read_all(f"{domain} helper(s)", read, list(titles))
    return [{**config, "name": titles[entry_id]} for entry_id, config in results]


class HelperIdError(Exception):
    """HA created a helper under another id than its file asks for."""


def _slug(name: str) -> str:
    """The id HA derives from a helper name (close enough to tell a match)."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


class HAClient:
    """Home Assistant client with WebSocket and HTTP support."""

    def __init__(self, url: str, token: str) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self._ws_session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._msg_id = 0
        self._ha_version: str | None = None
        # Cache for config entries (avoids redundant API calls during sync)
        self._config_entries_cache: list[dict[str, Any]] | None = None
        # Cache for entity registry (avoids fetching /api/states for discovery)
        self._entity_registry_cache: list[dict[str, Any]] | None = None
        # One WebSocket command at a time: each waits for its reply by reading
        # the socket, so two in flight would read (and drop) each other's.
        self._ws_lock = asyncio.Lock()

    @logfire.instrument("Connecting to Home Assistant")
    async def connect(self) -> None:
        """Connect to Home Assistant via WebSocket."""
        ws_url = self.url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = f"{ws_url}/api/websocket"

        self._ws_session = aiohttp.ClientSession()
        try:
            self._ws = await self._ws_session.ws_connect(ws_url)

            # Receive auth_required
            msg = await self._ws.receive_json()
            if msg.get("type") != "auth_required":
                raise ConnectionFailed(f"Unexpected message: {msg}")
            self._ha_version = msg.get("ha_version")
            logfire.info("Connected to Home Assistant {ha_version}", ha_version=self._ha_version)

            # Send authentication
            await self._ws.send_json({"type": "auth", "access_token": self.token})

            # Receive auth result
            msg = await self._ws.receive_json()
            if msg.get("type") == "auth_invalid":
                raise AuthenticationFailed(msg.get("message", "Authentication failed"))
            if msg.get("type") != "auth_ok":
                raise ConnectionFailed(f"Unexpected auth response: {msg}")

        except aiohttp.ClientError as e:
            await self._cleanup_ws()
            logfire.error("WebSocket connection failed: {error}", error=str(e))
            raise ConnectionFailed(str(e)) from e

    async def _cleanup_ws(self) -> None:
        """Clean up WebSocket resources."""
        if self._ws:
            await self._ws.close()
            self._ws = None
        if self._ws_session:
            await self._ws_session.close()
            self._ws_session = None

    async def disconnect(self) -> None:
        """Disconnect from Home Assistant."""
        await self._cleanup_ws()
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None

    @property
    def http(self) -> httpx.AsyncClient:
        """Get the HTTP client."""
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                base_url=self.url,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
                timeout=30.0,
            )
        return self._http_client

    def _check_response(self, response: httpx.Response) -> None:
        """Check response and raise HAAPIError with details if failed."""
        if response.is_error:
            raise HAAPIError(response)

    async def send_command(self, command_type: str, **kwargs: Any) -> Any:
        """Send a WebSocket command and return the result."""
        if not self._ws:
            raise NotConnected("Not connected to Home Assistant")

        with logfire.span(
            "WebSocket: {command_type}", command_type=command_type, request=kwargs
        ) as span:
            async with self._ws_lock:
                try:
                    return await self._send_command_with_reconnect(command_type, kwargs, span)
                finally:
                    if command_type == "call_service" or command_type.endswith(WRITE_COMMANDS):
                        self._wrote()

    async def _send_command_with_reconnect(
        self, command_type: str, kwargs: dict[str, Any], span: Any
    ) -> Any:
        """Send a command, reconnecting and retrying once if the socket was closed."""
        try:
            return await self._send_command_once(command_type, kwargs, span)
        except ConnectionFailed:
            # The connection can idle out (or HA can close it) while other
            # syncers do slow HTTP work between commands. Reconnect and
            # retry once instead of failing the whole operation.
            logfire.warning(
                "WebSocket connection lost; reconnecting and retrying {command_type}",
                command_type=command_type,
            )
            await self._cleanup_ws()
            await self.connect()
            return await self._send_command_once(command_type, kwargs, span)

    async def _send_command_once(self, command_type: str, kwargs: dict[str, Any], span: Any) -> Any:
        """Send a command on the current connection and wait for its response.

        Raises ConnectionFailed if the connection turns out to be closed, so
        the caller can reconnect and retry.
        """
        assert self._ws is not None
        self._msg_id += 1
        msg_id = self._msg_id

        try:
            await self._ws.send_json({"id": msg_id, "type": command_type, **kwargs})
        except (ConnectionResetError, aiohttp.ClientError) as e:
            raise ConnectionFailed(str(e)) from e

        # Wait for response with matching ID
        while True:
            msg = await self._ws.receive()
            if msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                raise ConnectionFailed(
                    f"WebSocket connection closed while waiting for {command_type} response"
                )
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            response = msg.json()
            if response.get("id") == msg_id:
                if not response.get("success", True):
                    error = response.get("error", {})
                    code = error.get("code", "error")
                    msg_text = error.get("message", "Unknown error")
                    logfire.warning(
                        "WebSocket command failed: {code}: {msg}", code=code, msg=msg_text
                    )
                    raise Exception(f"{code}: {msg_text}")
                result = response.get("result")
                span.set_attribute("response", result)
                return result
            # Skip events and other messages

    @logfire.instrument("Call service: {domain}.{service}")
    async def call_service(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        target: dict[str, Any] | None = None,
    ) -> Any:
        """Call a Home Assistant service."""
        kwargs: dict[str, Any] = {"domain": domain, "service": service}
        if service_data:
            kwargs["service_data"] = service_data
        if target:
            kwargs["target"] = target
        return await self.send_command("call_service", **kwargs)

    # --- Dashboard (Lovelace) Commands ---

    @logfire.instrument("Get dashboards")
    async def get_dashboards(self) -> list[dict[str, Any]]:
        """List all dashboards."""
        result = await self.send_command("lovelace/dashboards/list")
        return result if isinstance(result, list) else []

    @logfire.instrument("Get dashboard config: {url_path}")
    async def get_dashboard_config(self, url_path: str | None = None) -> dict[str, Any]:
        """Get dashboard configuration."""
        kwargs = {}
        if url_path is not None:
            kwargs["url_path"] = url_path
        result = await self.send_command("lovelace/config", **kwargs)
        return result if isinstance(result, dict) else {}

    @logfire.instrument("Save dashboard config: {url_path}")
    async def save_dashboard_config(
        self, config: dict[str, Any], url_path: str | None = None
    ) -> None:
        """Save dashboard configuration."""
        kwargs: dict[str, Any] = {"config": config}
        if url_path is not None:
            kwargs["url_path"] = url_path
        await self.send_command("lovelace/config/save", **kwargs)

    @logfire.instrument("Create dashboard: {url_path}")
    async def create_dashboard(
        self,
        url_path: str,
        title: str,
        icon: str | None = None,
        show_in_sidebar: bool = True,
        require_admin: bool = False,
    ) -> None:
        """Create a new dashboard."""
        kwargs: dict[str, Any] = {
            "url_path": url_path,
            "title": title,
            "show_in_sidebar": show_in_sidebar,
            "require_admin": require_admin,
            "mode": "storage",  # UI-managed dashboard
        }
        if icon:
            kwargs["icon"] = icon
        await self.send_command("lovelace/dashboards/create", **kwargs)

    @logfire.instrument("Update dashboard: {dashboard_id}")
    async def update_dashboard(
        self,
        dashboard_id: str,
        title: str | None = None,
        icon: str | None = None,
        show_in_sidebar: bool | None = None,
        require_admin: bool | None = None,
    ) -> None:
        """Update dashboard metadata."""
        kwargs: dict[str, Any] = {"dashboard_id": dashboard_id}
        if title is not None:
            kwargs["title"] = title
        if icon is not None:
            kwargs["icon"] = icon
        if show_in_sidebar is not None:
            kwargs["show_in_sidebar"] = show_in_sidebar
        if require_admin is not None:
            kwargs["require_admin"] = require_admin
        await self.send_command("lovelace/dashboards/update", **kwargs)

    @logfire.instrument("Delete dashboard: {dashboard_id}")
    async def delete_dashboard(self, dashboard_id: str) -> None:
        """Delete a dashboard."""
        await self.send_command("lovelace/dashboards/delete", dashboard_id=dashboard_id)

    # --- Automation Commands ---

    @logfire.instrument("Get automations")
    async def get_automations(self) -> list[str]:
        """Get all automation config IDs via entity registry."""
        entities = await self.get_entity_registry_cached()
        return [
            e["unique_id"] for e in entities if e.get("entity_id", "").startswith("automation.")
        ]

    @logfire.instrument("Get automation config: {automation_id}")
    async def get_automation_config(self, automation_id: str) -> dict[str, Any]:
        """Get automation configuration."""
        response = await self.http.get(f"/api/config/automation/config/{automation_id}")
        if response.status_code == 404:
            return {}
        self._check_response(response)
        return response.json()

    @logfire.instrument("Get loaded automation configs")
    async def get_automation_live_configs(
        self, automation_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """The configs these automations are running with, by id, over the WebSocket.

        `automation/config` answers from memory in well under a millisecond,
        where the REST config endpoint re-reads automations.yaml for every
        automation (100-200 ms each, and HA hardly runs them in parallel). It
        is not quite the same question: it also answers for automations
        defined elsewhere in YAML, which the REST endpoint 404s, and after an
        edit to the file that hasn't been reloaded it gives the old config.
        See AutomationSyncer.get_remote_entities for how it's used.

        An automation it can't answer for (not loaded) is left out.
        """
        entities = await self.get_entity_registry_cached()
        entity_ids = {
            e["unique_id"]: e["entity_id"]
            for e in entities
            if e.get("entity_id", "").startswith("automation.")
        }
        result: dict[str, dict[str, Any]] = {}
        for automation_id in automation_ids:
            entity_id = entity_ids.get(automation_id)
            if not entity_id:
                continue
            try:
                response = await self.send_command("automation/config", entity_id=entity_id)
            except Exception:
                continue  # left to the REST read
            config = response.get("config") if isinstance(response, dict) else None
            if isinstance(config, dict):
                result[automation_id] = config
        return result

    @logfire.instrument("Save automation config: {automation_id}")
    async def save_automation_config(self, automation_id: str, config: dict[str, Any]) -> None:
        """Save automation configuration."""
        response = await self.http.post(
            f"/api/config/automation/config/{automation_id}",
            json=config,
        )
        self._wrote()
        self._check_response(response)

    @logfire.instrument("Delete automation: {automation_id}")
    async def delete_automation(self, automation_id: str) -> None:
        """Delete an automation."""
        response = await self.http.delete(f"/api/config/automation/config/{automation_id}")
        self._wrote()
        self._check_response(response)

    @logfire.instrument("Reload automations")
    async def reload_automations(self) -> None:
        """Reload automations."""
        await self.call_service("automation", "reload")

    # --- Script Commands ---

    @logfire.instrument("Get scripts")
    async def get_scripts(self) -> list[str]:
        """Get all script IDs via entity registry."""
        entities = await self.get_entity_registry_cached()
        return [
            e["entity_id"].removeprefix("script.")
            for e in entities
            if e.get("entity_id", "").startswith("script.")
        ]

    @logfire.instrument("Get script config: {script_id}")
    async def get_script_config(self, script_id: str) -> dict[str, Any]:
        """Get script configuration."""
        response = await self.http.get(f"/api/config/script/config/{script_id}")
        if response.status_code == 404:
            return {}
        self._check_response(response)
        return response.json()

    @logfire.instrument("Save script config: {script_id}")
    async def save_script_config(self, script_id: str, config: dict[str, Any]) -> None:
        """Save script configuration."""
        response = await self.http.post(
            f"/api/config/script/config/{script_id}",
            json=config,
        )
        self._wrote()
        self._check_response(response)

    @logfire.instrument("Delete script: {script_id}")
    async def delete_script(self, script_id: str) -> None:
        """Delete a script."""
        response = await self.http.delete(f"/api/config/script/config/{script_id}")
        self._wrote()
        self._check_response(response)

    @logfire.instrument("Reload scripts")
    async def reload_scripts(self) -> None:
        """Reload scripts."""
        await self.call_service("script", "reload")

    # --- Scene Commands ---

    @logfire.instrument("Get scenes")
    async def get_scenes(self) -> list[str]:
        """Get all scene config IDs via entity registry.

        Uses unique_id (the storage config id) rather than the object_id, since
        HA's /api/config/scene/config/<id> endpoint is keyed by that id. For UI
        scenes the object_id (slugified name) differs from it.
        """
        entities = await self.get_entity_registry_cached()
        return [e["unique_id"] for e in entities if e.get("entity_id", "").startswith("scene.")]

    @logfire.instrument("Get scene config: {scene_id}")
    async def get_scene_config(self, scene_id: str) -> dict[str, Any]:
        """Get scene configuration."""
        response = await self.http.get(f"/api/config/scene/config/{scene_id}")
        if response.status_code == 404:
            return {}
        self._check_response(response)
        return response.json()

    @logfire.instrument("Save scene config: {scene_id}")
    async def save_scene_config(self, scene_id: str, config: dict[str, Any]) -> None:
        """Save scene configuration."""
        response = await self.http.post(
            f"/api/config/scene/config/{scene_id}",
            json=config,
        )
        self._wrote()
        self._check_response(response)

    @logfire.instrument("Delete scene: {scene_id}")
    async def delete_scene(self, scene_id: str) -> None:
        """Delete a scene."""
        response = await self.http.delete(f"/api/config/scene/config/{scene_id}")
        self._wrote()
        self._check_response(response)

    @logfire.instrument("Reload scenes")
    async def reload_scenes(self) -> None:
        """Reload scenes."""
        await self.call_service("scene", "reload")

    # --- Helper Commands (via WebSocket) ---

    @logfire.instrument("Get {helper_type}s")
    async def _get_helpers(self, helper_type: str) -> list[dict[str, Any]]:
        """Get all helpers of a specific type."""
        result = await self.send_command(f"{helper_type}/list")
        return result if isinstance(result, list) else []

    @logfire.instrument("Create {helper_type}")
    async def _create_helper(self, helper_type: str, config: dict[str, Any]) -> dict[str, Any]:
        """Create a helper and return the created item with its ID.

        HA ignores a requested id: it slugifies the helper's `name` at creation and
        never changes the id afterwards, so a helper whose name doesn't slugify to its
        file's `id` got another entity id than the one automations reference. When the
        config has an id, create the helper under that id as its name, then give it its
        real name with an update. If HA still picks another id (the id is taken, so it
        adds a suffix), remove what was created and raise HelperIdError.
        """
        # 'id' can't be sent: it would clash with the WebSocket message id field.
        config_copy = {k: v for k, v in config.items() if k != "id"}
        wanted = config.get("id")
        name = config_copy.get("name")
        if not wanted or not name:
            result = await self.send_command(f"{helper_type}/create", **config_copy)
            return result if isinstance(result, dict) else {}
        # A name that already slugifies to the id is created as it is; any other is
        # created under the id and renamed after. Either way HA may still pick another
        # id (taken, so it adds a suffix), which is checked below in both cases.
        name_matches = name == wanted or _slug(str(name)) == wanted
        create_name = name if name_matches else wanted
        result = await self.send_command(
            f"{helper_type}/create", **{**config_copy, "name": create_name}
        )
        created: dict[str, Any] = result if isinstance(result, dict) else {}
        got = created.get("id")
        if got != wanted:
            if got:
                await self._delete_helper(helper_type, str(got))
            raise HelperIdError(
                f"{helper_type}: HA created id {got!r} instead of {wanted!r} "
                f"(is {helper_type}.{wanted} taken?); removed it again, nothing created"
            )
        if not name_matches:
            await self._update_helper(helper_type, wanted, config_copy)
        return {**created, **config_copy, "id": wanted}

    @logfire.instrument("Update {helper_type}: {helper_id}")
    async def _update_helper(
        self, helper_type: str, helper_id: str, config: dict[str, Any]
    ) -> None:
        """Update a helper."""
        config_copy = {k: v for k, v in config.items() if k != "id"}
        await self.send_command(
            f"{helper_type}/update", **{f"{helper_type}_id": helper_id, **config_copy}
        )

    @logfire.instrument("Delete {helper_type}: {helper_id}")
    async def _delete_helper(self, helper_type: str, helper_id: str) -> None:
        """Delete a helper."""
        await self.send_command(f"{helper_type}/delete", **{f"{helper_type}_id": helper_id})

    # Input Boolean
    async def get_input_booleans(self) -> list[dict[str, Any]]:
        return await self._get_helpers("input_boolean")

    async def create_input_boolean(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("input_boolean", config)

    async def update_input_boolean(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("input_boolean", helper_id, config)

    async def delete_input_boolean(self, helper_id: str) -> None:
        await self._delete_helper("input_boolean", helper_id)

    # Input Number
    async def get_input_numbers(self) -> list[dict[str, Any]]:
        return await self._get_helpers("input_number")

    async def create_input_number(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("input_number", config)

    async def update_input_number(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("input_number", helper_id, config)

    async def delete_input_number(self, helper_id: str) -> None:
        await self._delete_helper("input_number", helper_id)

    # Input Select
    async def get_input_selects(self) -> list[dict[str, Any]]:
        return await self._get_helpers("input_select")

    async def create_input_select(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("input_select", config)

    async def update_input_select(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("input_select", helper_id, config)

    async def delete_input_select(self, helper_id: str) -> None:
        await self._delete_helper("input_select", helper_id)

    # Input Text
    async def get_input_texts(self) -> list[dict[str, Any]]:
        return await self._get_helpers("input_text")

    async def create_input_text(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("input_text", config)

    async def update_input_text(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("input_text", helper_id, config)

    async def delete_input_text(self, helper_id: str) -> None:
        await self._delete_helper("input_text", helper_id)

    # Input Datetime
    async def get_input_datetimes(self) -> list[dict[str, Any]]:
        return await self._get_helpers("input_datetime")

    async def create_input_datetime(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("input_datetime", config)

    async def update_input_datetime(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("input_datetime", helper_id, config)

    async def delete_input_datetime(self, helper_id: str) -> None:
        await self._delete_helper("input_datetime", helper_id)

    # Input Button
    async def get_input_buttons(self) -> list[dict[str, Any]]:
        return await self._get_helpers("input_button")

    async def create_input_button(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("input_button", config)

    async def update_input_button(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("input_button", helper_id, config)

    async def delete_input_button(self, helper_id: str) -> None:
        await self._delete_helper("input_button", helper_id)

    # Timer
    async def get_timers(self) -> list[dict[str, Any]]:
        return await self._get_helpers("timer")

    async def create_timer(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("timer", config)

    async def update_timer(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("timer", helper_id, config)

    async def delete_timer(self, helper_id: str) -> None:
        await self._delete_helper("timer", helper_id)

    # Schedule
    async def get_schedules(self) -> list[dict[str, Any]]:
        return await self._get_helpers("schedule")

    async def create_schedule(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("schedule", config)

    async def update_schedule(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("schedule", helper_id, config)

    async def delete_schedule(self, helper_id: str) -> None:
        await self._delete_helper("schedule", helper_id)

    # Counter
    async def get_counters(self) -> list[dict[str, Any]]:
        return await self._get_helpers("counter")

    async def create_counter(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._create_helper("counter", config)

    async def update_counter(self, helper_id: str, config: dict[str, Any]) -> None:
        await self._update_helper("counter", helper_id, config)

    async def delete_counter(self, helper_id: str) -> None:
        await self._delete_helper("counter", helper_id)

    @logfire.instrument("Reload helpers")
    async def reload_helpers(self) -> None:
        """Reload all helper integrations."""
        for domain in [
            "input_boolean",
            "input_number",
            "input_select",
            "input_text",
            "input_datetime",
            "input_button",
            "timer",
            "schedule",
            "counter",
        ]:
            with contextlib.suppress(Exception):
                await self.call_service(domain, "reload")

    # --- Config Entry-based Helpers (template, group) ---

    @logfire.instrument("Get config entries: {domain}")
    async def get_config_entries(self, domain: str | None = None) -> list[dict[str, Any]]:
        """Get all config entries, optionally filtered by domain.

        Results are cached in memory for the duration of the client session.
        Cache is invalidated when config entries are created, updated, or deleted.
        """
        if self._config_entries_cache is None:
            result = await self.send_command("config_entries/get")
            self._config_entries_cache = result if isinstance(result, list) else []

        entries = self._config_entries_cache
        if domain:
            entries = [e for e in entries if e.get("domain") == domain]
        return entries

    def invalidate_config_entries_cache(self) -> None:
        """Invalidate the config entries cache.

        Call this after creating, updating, or deleting config entries. The
        entity registry is forgotten too: those writes add, remove and rename
        entities.
        """
        self._wrote()

    @logfire.instrument("Get config entry options: {entry_id}")
    async def get_config_entry_options(self, entry_id: str) -> dict[str, Any]:
        """Get config entry options by walking an options flow and aborting it.

        The first step's current values (each field's suggested_value) are
        returned flat, as always. Some helpers have more steps (a
        generic_thermostat's `presets`): each step is only shown once the one
        before is submitted, so those are read by submitting every step its
        own current values and reading the next, and their values are returned
        under `steps`, keyed by step id ({"steps": {"presets": {...}}}).

        Nothing changes in HA: an options flow only saves when its last step
        is submitted, and this never submits a step HA marks as the last one
        (`last_step: true`) or one it can't say about (`last_step` missing,
        which a flow whose next step is chosen at run time reports). The flow
        is aborted (DELETE) at the end. Checked against generic_thermostat:
        the entry's `modified_at` is unchanged after a read.
        """
        base = "/api/config/config_entries/options/flow"
        response = await self.http.post(
            base, json={"handler": entry_id, "show_advanced_options": True}
        )
        self._check_response(response)
        flow_data = response.json()
        flow_id = flow_data.get("flow_id")

        try:
            if flow_data.get("type") != "form":
                # An abort ("not_supported", say) or a menu: no current
                # values to read. An empty config here would read as a helper
                # with every option cleared.
                what = flow_data.get("reason") or flow_data.get("step_id")
                raise ValueError(
                    f"Options flow for {entry_id} opened with "
                    f"{flow_data.get('type')!r} ({what}), not a form to read"
                )
            config: dict[str, Any] = {
                "entry_id": entry_id,
                # The entity type (sensor, binary_sensor, etc.) for template/group
                "step_id": flow_data.get("step_id"),
                **schema_values(flow_data.get("data_schema")),
            }
            steps = await self._read_later_steps(base, entry_id, flow_data)
            if steps:
                config["steps"] = steps
            return config
        finally:
            # Clean up the flow (one that already ended just answers 404)
            if flow_id:
                with contextlib.suppress(Exception):
                    await self.http.delete(f"{base}/{flow_id}")

    async def _read_later_steps(
        self, base: str, entry_id: str, flow_data: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Read the options flow steps after the first; see get_config_entry_options."""
        steps: dict[str, dict[str, Any]] = {}
        current = flow_data
        for _ in range(MAX_FLOW_STEPS):
            if current.get("type") != "form" or current.get("last_step") is not False:
                return steps
            submit = shape_for_schema(
                current.get("data_schema"), schema_values(current.get("data_schema"))
            )
            response = await self.http.post(f"{base}/{current['flow_id']}", json=submit)
            self._check_response(response)
            current = response.json()
            if current.get("type") != "form":
                # last_step said there was more; HA ended the flow instead.
                raise ValueError(
                    f"Options flow for {entry_id} ended ({current.get('type')}) "
                    "where HA announced another step"
                )
            if current.get("errors"):
                # Its current options don't validate (an entity it uses was
                # removed, say), so the next step can't be reached.
                raise ValueError(
                    f"Options flow for {entry_id} rejected its own current values "
                    f"at step {current.get('step_id')}: {current['errors']}"
                )
            steps[current["step_id"]] = schema_values(current.get("data_schema"))
        raise ValueError(f"Options flow for {entry_id} has more than {MAX_FLOW_STEPS} steps")

    @logfire.instrument("Update config entry title: {entry_id}")
    async def update_config_entry_title(self, entry_id: str, title: str) -> None:
        """Set a config entry's title.

        A helper's options flow cannot change its name (it is only asked for at
        creation, and becomes the entry title), so a rename has to go here.
        """
        await self.send_command("config_entries/update", entry_id=entry_id, title=title)
        self.invalidate_config_entries_cache()

    @logfire.instrument("Delete config entry: {entry_id}")
    async def delete_config_entry(self, entry_id: str) -> None:
        """Delete a config entry."""
        response = await self.http.delete(f"/api/config/config_entries/entry/{entry_id}")
        self._check_response(response)
        self.invalidate_config_entries_cache()

    async def _drive_flow_to_completion(
        self,
        base_url: str,
        result: dict[str, Any],
        form_data: dict[str, Any],
        steps: dict[str, Any] | None = None,
        max_steps: int = MAX_FLOW_STEPS,
    ) -> dict[str, Any]:
        """Submit successive form steps until the flow finishes.

        Some helpers (e.g. generic_thermostat, filter) have multi-step options/config
        flows: the first submit returns another `form` rather than `create_entry`.
        Submitting only the first step abandons the flow and leaves the entry's
        options unset. This drives the flow forward. Each later step gets:

        - its values from `steps` (the file's `steps: {<step_id>: {...}}`, as
          pull writes it) when the file has that step: they are the step's
          whole state, so a value left out is cleared;
        - otherwise the step's current values (the suggested_value HA shows),
          overlaid with any matching top-level form_data. A step the file
          doesn't describe is kept as it is in HA, never cleared: submitting
          a step with nothing is what wiped a generic_thermostat's presets.

        Args:
            base_url: Flow endpoint base, e.g. "/api/config/config_entries/options/flow".
            result: The flow result after the initial submit.
            form_data: All available config fields (filtered per step).
            steps: Later steps' values by step id.
        """
        flow_id = result.get("flow_id")
        for _ in range(max_steps):
            result_type = result.get("type")
            if result_type == "create_entry":
                return result
            if result.get("errors"):
                raise ValueError(f"Flow errors: {result['errors']}")
            if result_type != "form":
                raise ValueError(f"Unexpected flow result: {result}")

            schema = result.get("data_schema")
            step_id = result.get("step_id")
            if steps and step_id in steps:
                step_values = steps[step_id] or {}
            else:
                step_values = {**schema_values(schema), **form_data}
            step_data = shape_for_schema(schema, step_values)

            response = await self.http.post(f"{base_url}/{flow_id}", json=step_data)
            self._check_response(response)
            result = response.json()

        raise ValueError(f"Flow did not complete after {max_steps} steps")

    @logfire.instrument("Create config entry: {domain}")
    async def create_config_entry(
        self,
        domain: str,
        config: dict[str, Any],
        menu_step: str | None = None,
    ) -> str:
        """Create a config entry via config flow.

        Args:
            domain: The integration domain (e.g., 'template', 'group')
            config: The configuration data for the entry
            menu_step: For domains with a menu (like template), the entity type to create

        Returns:
            The entry_id of the created config entry
        """
        # Start the config flow
        response = await self.http.post(
            "/api/config/config_entries/flow",
            json={"handler": domain, "show_advanced_options": True},
        )
        self._check_response(response)
        flow_data = response.json()
        flow_id = flow_data["flow_id"]

        try:
            # Handle menu step if needed (e.g., template entity type selection)
            if flow_data.get("type") == "menu" and menu_step:
                response = await self.http.post(
                    f"/api/config/config_entries/flow/{flow_id}",
                    json={"next_step_id": menu_step},
                )
                self._check_response(response)
                flow_data = response.json()

            # Submit the form data
            # Filter out internal fields (but keep "name" - it's required for creation)
            form_data = {
                k: v
                for k, v in config.items()
                if k not in ("entry_id", "step_id", "steps") and v is not None
            }

            response = await self.http.post(
                f"/api/config/config_entries/flow/{flow_id}",
                json=form_data,
            )
            self._check_response(response)
            result = response.json()

            # Drive multi-step flows (e.g. generic_thermostat presets) to completion
            result = await self._drive_flow_to_completion(
                "/api/config/config_entries/flow", result, form_data, config.get("steps")
            )

            entry_id = result["result"]["entry_id"]
            logfire.info("Created config entry {entry_id}", entry_id=entry_id)
            self.invalidate_config_entries_cache()
            return entry_id

        except Exception:
            # Clean up the flow on error
            with contextlib.suppress(Exception):
                await self.http.delete(f"/api/config/config_entries/flow/{flow_id}")
            raise

    @logfire.instrument("Update config entry: {entry_id}")
    async def update_config_entry(self, entry_id: str, config: dict[str, Any]) -> None:
        """Update a config entry via options flow.

        Args:
            entry_id: The config entry ID to update
            config: The new configuration data
        """
        # Start the options flow
        response = await self.http.post(
            "/api/config/config_entries/options/flow",
            json={"handler": entry_id, "show_advanced_options": True},
        )
        self._check_response(response)
        flow_data = response.json()
        flow_id = flow_data["flow_id"]

        try:
            # Filter out internal fields (name is excluded because options flows
            # don't handle name changes - name is set during creation as entry title)
            form_data = {
                k: v
                for k, v in config.items()
                if k not in ("entry_id", "step_id", "name", "steps") and v is not None
            }

            # Submit the form data, driving multi-step flows to completion
            response = await self.http.post(
                f"/api/config/config_entries/options/flow/{flow_id}",
                json=form_data,
            )
            self._check_response(response)
            result = response.json()

            await self._drive_flow_to_completion(
                "/api/config/config_entries/options/flow", result, form_data, config.get("steps")
            )

            self.invalidate_config_entries_cache()

        except Exception:
            # Clean up the flow on error
            with contextlib.suppress(Exception):
                await self.http.delete(f"/api/config/config_entries/options/flow/{flow_id}")
            raise

    # Template Helpers
    async def get_template_helpers(self, entry_ids: set[str] | None = None) -> list[dict[str, Any]]:
        """Get all template helpers (see read_config_entry_helpers)."""
        return await read_config_entry_helpers(self, "template", entry_ids)

    async def create_template_helper(self, entity_type: str, config: dict[str, Any]) -> str:
        """Create a template helper.

        Args:
            entity_type: The entity type (sensor, binary_sensor, switch, etc.)
            config: The configuration data

        Returns:
            The entry_id of the created config entry
        """
        return await self.create_config_entry("template", config, menu_step=entity_type)

    async def update_template_helper(self, entry_id: str, config: dict[str, Any]) -> None:
        """Update a template helper."""
        await self.update_config_entry(entry_id, config)

    async def delete_template_helper(self, entry_id: str) -> None:
        """Delete a template helper."""
        await self.delete_config_entry(entry_id)

    # Group Helpers
    async def get_group_helpers(self, entry_ids: set[str] | None = None) -> list[dict[str, Any]]:
        """Get all group helpers (see read_config_entry_helpers)."""
        return await read_config_entry_helpers(self, "group", entry_ids)

    async def create_group_helper(self, entity_type: str, config: dict[str, Any]) -> str:
        """Create a group helper.

        Args:
            entity_type: The entity type (binary_sensor, sensor, light, etc.)
            config: The configuration data

        Returns:
            The entry_id of the created config entry
        """
        return await self.create_config_entry("group", config, menu_step=entity_type)

    async def update_group_helper(self, entry_id: str, config: dict[str, Any]) -> None:
        """Update a group helper."""
        await self.update_config_entry(entry_id, config)

    async def delete_group_helper(self, entry_id: str) -> None:
        """Delete a group helper."""
        await self.delete_config_entry(entry_id)

    # Integration Helpers (Riemann sum integral)
    async def get_integration_helpers(
        self, entry_ids: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Get all integration helpers (see read_config_entry_helpers)."""
        return await read_config_entry_helpers(self, "integration", entry_ids)

    async def create_integration_helper(self, config: dict[str, Any]) -> str:
        """Create an integration helper."""
        return await self.create_config_entry("integration", config)

    async def update_integration_helper(self, entry_id: str, config: dict[str, Any]) -> None:
        """Update an integration helper."""
        await self.update_config_entry(entry_id, config)

    async def delete_integration_helper(self, entry_id: str) -> None:
        """Delete an integration helper."""
        await self.delete_config_entry(entry_id)

    # Utility Meter Helpers
    async def get_utility_meter_helpers(
        self, entry_ids: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Get all utility meter helpers (see read_config_entry_helpers)."""
        return await read_config_entry_helpers(self, "utility_meter", entry_ids)

    async def create_utility_meter_helper(self, config: dict[str, Any]) -> str:
        """Create a utility meter helper."""
        return await self.create_config_entry("utility_meter", config)

    async def update_utility_meter_helper(self, entry_id: str, config: dict[str, Any]) -> None:
        """Update a utility meter helper."""
        await self.update_config_entry(entry_id, config)

    async def delete_utility_meter_helper(self, entry_id: str) -> None:
        """Delete a utility meter helper."""
        await self.delete_config_entry(entry_id)

    # Threshold Helpers
    async def get_threshold_helpers(
        self, entry_ids: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Get all threshold helpers (see read_config_entry_helpers)."""
        return await read_config_entry_helpers(self, "threshold", entry_ids)

    async def create_threshold_helper(self, config: dict[str, Any]) -> str:
        """Create a threshold helper."""
        return await self.create_config_entry("threshold", config)

    async def update_threshold_helper(self, entry_id: str, config: dict[str, Any]) -> None:
        """Update a threshold helper."""
        await self.update_config_entry(entry_id, config)

    async def delete_threshold_helper(self, entry_id: str) -> None:
        """Delete a threshold helper."""
        await self.delete_config_entry(entry_id)

    # Time of Day (TOD) Helpers
    async def get_tod_helpers(self, entry_ids: set[str] | None = None) -> list[dict[str, Any]]:
        """Get all time of day helpers (see read_config_entry_helpers)."""
        return await read_config_entry_helpers(self, "tod", entry_ids)

    async def create_tod_helper(self, config: dict[str, Any]) -> str:
        """Create a time of day helper."""
        return await self.create_config_entry("tod", config)

    async def update_tod_helper(self, entry_id: str, config: dict[str, Any]) -> None:
        """Update a time of day helper."""
        await self.update_config_entry(entry_id, config)

    async def delete_tod_helper(self, entry_id: str) -> None:
        """Delete a time of day helper."""
        await self.delete_config_entry(entry_id)

    # --- Entity Registry Commands ---

    @logfire.instrument("Get entity registry")
    async def get_entity_registry(self) -> list[dict[str, Any]]:
        """Get all entity registry entries.

        Cached until this client next writes anything (see _wrote): the list
        runs to megabytes, and every helper syncer used to fetch it again,
        a few hundred milliseconds each time.
        """
        if self._entity_registry_cache is None:
            result = await self.send_command("config/entity_registry/list")
            self._entity_registry_cache = result if isinstance(result, list) else []
        return self._entity_registry_cache

    async def get_entity_registry_cached(self) -> list[dict[str, Any]]:
        """Get all entity registry entries (cached; same as get_entity_registry)."""
        return await self.get_entity_registry()

    def _wrote(self) -> None:
        """Forget what may have changed after a write: config entries and the entity registry."""
        self._config_entries_cache = None
        self._entity_registry_cache = None

    @logfire.instrument("Update entity registry: {entity_id}")
    async def update_entity_registry(
        self,
        entity_id: str,
        *,
        new_entity_id: str | None = None,
        name: str | None = None,
        icon: str | None = None,
        disabled_by: str | None = None,
        hidden_by: str | None = None,
        area_id: str | None = None,
    ) -> dict[str, Any]:
        """Update an entity registry entry.

        Args:
            entity_id: Current entity_id to update
            new_entity_id: New entity_id (for renaming)
            name: Custom name override
            icon: Custom icon override
            disabled_by: Disable reason or None to enable
            hidden_by: Hide reason or None to show
            area_id: Area ID to assign

        Returns:
            Updated entity registry entry
        """
        kwargs: dict[str, Any] = {"entity_id": entity_id}
        if new_entity_id is not None:
            kwargs["new_entity_id"] = new_entity_id
        if name is not None:
            kwargs["name"] = name
        if icon is not None:
            kwargs["icon"] = icon
        if disabled_by is not None:
            kwargs["disabled_by"] = disabled_by
        if hidden_by is not None:
            kwargs["hidden_by"] = hidden_by
        if area_id is not None:
            kwargs["area_id"] = area_id

        result = await self.send_command("config/entity_registry/update", **kwargs)
        return result if isinstance(result, dict) else {}

    async def get_entities_for_config_entry(self, entry_id: str) -> list[dict[str, Any]]:
        """Get all entity registry entries for a config entry.

        Args:
            entry_id: Config entry ID

        Returns:
            List of entity registry entries with matching config_entry_id
        """
        all_entities = await self.get_entity_registry()
        return [e for e in all_entities if e.get("config_entry_id") == entry_id]

    # --- Utility Methods ---

    # --- State Methods ---

    @logfire.instrument("Get entity state: {entity_id}")
    async def get_entity_state(self, entity_id: str) -> dict[str, Any] | None:
        """Get state for a specific entity."""
        response = await self.http.get(f"/api/states/{entity_id}")
        if response.status_code == 404:
            return None
        self._check_response(response)
        return response.json()

    @logfire.instrument("Get history: {entity_ids}")
    async def get_history(
        self,
        entity_ids: list[str],
        start: datetime,
        end: datetime,
        attributes: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """State changes of each entity between start and end, oldest first.

        Read-only (HA's history API). Each entity's first entry is its state at
        `start`, not a change. Without `attributes`, entries carry only `state`
        and `last_changed`. With it, every change is returned, attribute-only
        ones included (HA leaves those out unless asked), each with its
        `attributes` and `last_updated`.

        Only what the recorder kept is there: as far back as its
        `purge_keep_days` (10 days by default), and nothing for an entity it
        excludes. An entity with no entries may be quiet, unrecorded or
        unknown; ask `get_entity_state` to tell them apart.
        """
        params = {"filter_entity_id": ",".join(entity_ids), "end_time": end.isoformat()}
        if attributes:
            params["significant_changes_only"] = "0"
        else:
            params |= {"minimal_response": "", "no_attributes": ""}
        response = await self.http.get(f"/api/history/period/{start.isoformat()}", params=params)
        self._check_response(response)
        found = {rows[0]["entity_id"]: rows for rows in response.json() if rows}
        return {entity_id: found.get(entity_id, []) for entity_id in entity_ids}

    @logfire.instrument("Check HA config")
    async def check_config(self) -> dict[str, Any]:
        """Check Home Assistant configuration validity."""
        response = await self.http.post("/api/config/core/check_config")
        self._check_response(response)
        return response.json()

    @logfire.instrument("Get HA config")
    async def get_config(self) -> dict[str, Any]:
        """Get Home Assistant configuration."""
        response = await self.http.get("/api/config")
        self._check_response(response)
        return response.json()

    @logfire.instrument("Render template")
    async def render_template(self, template: str, variables: dict[str, Any] | None = None) -> str:
        """Render a Jinja2 template using Home Assistant."""
        payload: dict[str, Any] = {"template": template}
        if variables:
            payload["variables"] = variables
        response = await self.http.post("/api/template", json=payload)
        self._check_response(response)
        return response.text

    @logfire.instrument("Validate template")
    async def validate_template(
        self, template: str, variables: dict[str, Any] | None = None
    ) -> tuple[bool, str]:
        """Validate a Jinja2 template, rendering it with `variables` if given."""
        try:
            result = await self.render_template(template, variables)
            return True, result
        except Exception as e:
            error_msg = str(e)
            if hasattr(e, "response"):
                with contextlib.suppress(Exception):
                    error_msg = e.response.text  # type: ignore
            return False, error_msg

    async def __aenter__(self) -> "HAClient":
        await self.connect()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.disconnect()
