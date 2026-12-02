"""Home Assistant WebSocket and HTTP client."""

import contextlib
from typing import Any

import aiohttp
import httpx
import logfire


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

    @logfire.instrument("Save automation config: {automation_id}")
    async def save_automation_config(self, automation_id: str, config: dict[str, Any]) -> None:
        """Save automation configuration."""
        response = await self.http.post(
            f"/api/config/automation/config/{automation_id}",
            json=config,
        )
        self._check_response(response)

    @logfire.instrument("Delete automation: {automation_id}")
    async def delete_automation(self, automation_id: str) -> None:
        """Delete an automation."""
        response = await self.http.delete(f"/api/config/automation/config/{automation_id}")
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
        self._check_response(response)

    @logfire.instrument("Delete script: {script_id}")
    async def delete_script(self, script_id: str) -> None:
        """Delete a script."""
        response = await self.http.delete(f"/api/config/script/config/{script_id}")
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
        self._check_response(response)

    @logfire.instrument("Delete scene: {scene_id}")
    async def delete_scene(self, scene_id: str) -> None:
        """Delete a scene."""
        response = await self.http.delete(f"/api/config/scene/config/{scene_id}")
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
        """Create a helper and return the created item with its generated ID."""
        # Strip 'id' from config - HA generates it from 'name', and including it
        # would conflict with the WebSocket message id field
        config_copy = {k: v for k, v in config.items() if k != "id"}
        result = await self.send_command(f"{helper_type}/create", **config_copy)
        return result if isinstance(result, dict) else {}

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

        Call this after creating, updating, or deleting config entries.
        """
        self._config_entries_cache = None

    @logfire.instrument("Get config entry options: {entry_id}")
    async def get_config_entry_options(self, entry_id: str) -> dict[str, Any]:
        """Get config entry options by creating and aborting an options flow.

        Returns the configuration data extracted from the options flow schema.
        """
        # Create an options flow to get the current configuration
        response = await self.http.post(
            "/api/config/config_entries/options/flow",
            json={"handler": entry_id, "show_advanced_options": True},
        )
        self._check_response(response)
        flow_data = response.json()

        # Extract configuration from data_schema suggested_values
        config: dict[str, Any] = {}
        for field in flow_data.get("data_schema", []):
            field_name = field.get("name")
            if field_name and "description" in field:
                suggested = field["description"].get("suggested_value")
                if suggested is not None:
                    config[field_name] = suggested
            # Handle expandable fields (like advanced_options)
            if field.get("type") == "expandable":
                for subfield in field.get("schema", []):
                    subfield_name = subfield.get("name")
                    if subfield_name and "description" in subfield:
                        suggested = subfield["description"].get("suggested_value")
                        if suggested is not None:
                            config[subfield_name] = suggested

        # Clean up the flow
        if "flow_id" in flow_data:
            await self.http.delete(
                f"/api/config/config_entries/options/flow/{flow_data['flow_id']}"
            )

        return {
            "entry_id": entry_id,
            "step_id": flow_data.get("step_id"),  # The entity type (sensor, binary_sensor, etc.)
            **config,
        }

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
        max_steps: int = 10,
    ) -> dict[str, Any]:
        """Submit successive form steps until the flow finishes.

        Some helpers (e.g. generic_thermostat, filter) have multi-step options/config
        flows: the first submit returns another `form` rather than `create_entry`.
        Submitting only the first step abandons the flow and leaves the entry's
        options unset. This drives the flow forward, sending each step the subset
        of form_data matching that step's schema (empty when none match, which
        completes optional steps like presets).

        Args:
            base_url: Flow endpoint base, e.g. "/api/config/config_entries/options/flow".
            result: The flow result after the initial submit.
            form_data: All available config fields (filtered per step).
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

            step_fields = {
                field.get("name")
                for field in (result.get("data_schema") or [])
                if field.get("name")
            }
            step_data = {k: v for k, v in form_data.items() if k in step_fields}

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
                if k not in ("entry_id", "step_id") and v is not None
            }

            response = await self.http.post(
                f"/api/config/config_entries/flow/{flow_id}",
                json=form_data,
            )
            self._check_response(response)
            result = response.json()

            # Drive multi-step flows (e.g. generic_thermostat presets) to completion
            result = await self._drive_flow_to_completion(
                "/api/config/config_entries/flow", result, form_data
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
                if k not in ("entry_id", "step_id", "name") and v is not None
            }

            # Submit the form data, driving multi-step flows to completion
            response = await self.http.post(
                f"/api/config/config_entries/options/flow/{flow_id}",
                json=form_data,
            )
            self._check_response(response)
            result = response.json()

            await self._drive_flow_to_completion(
                "/api/config/config_entries/options/flow", result, form_data
            )

            self.invalidate_config_entries_cache()

        except Exception:
            # Clean up the flow on error
            with contextlib.suppress(Exception):
                await self.http.delete(f"/api/config/config_entries/options/flow/{flow_id}")
            raise

    # Template Helpers
    async def get_template_helpers(self) -> list[dict[str, Any]]:
        """Get all template helpers with their configurations."""
        entries = await self.get_config_entries("template")
        result = []
        for entry in entries:
            try:
                config = await self.get_config_entry_options(entry["entry_id"])
                config["name"] = entry.get("title", "")
                result.append(config)
            except Exception:
                # Skip entries that can't be read
                pass
        return result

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
    async def get_group_helpers(self) -> list[dict[str, Any]]:
        """Get all group helpers with their configurations."""
        entries = await self.get_config_entries("group")
        result = []
        for entry in entries:
            try:
                config = await self.get_config_entry_options(entry["entry_id"])
                config["name"] = entry.get("title", "")
                result.append(config)
            except Exception:
                # Skip entries that can't be read
                pass
        return result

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
    async def get_integration_helpers(self) -> list[dict[str, Any]]:
        """Get all integration helpers with their configurations."""
        entries = await self.get_config_entries("integration")
        result = []
        for entry in entries:
            try:
                config = await self.get_config_entry_options(entry["entry_id"])
                config["name"] = entry.get("title", "")
                result.append(config)
            except Exception:
                pass
        return result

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
    async def get_utility_meter_helpers(self) -> list[dict[str, Any]]:
        """Get all utility meter helpers with their configurations."""
        entries = await self.get_config_entries("utility_meter")
        result = []
        for entry in entries:
            try:
                config = await self.get_config_entry_options(entry["entry_id"])
                config["name"] = entry.get("title", "")
                result.append(config)
            except Exception:
                pass
        return result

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
    async def get_threshold_helpers(self) -> list[dict[str, Any]]:
        """Get all threshold helpers with their configurations."""
        entries = await self.get_config_entries("threshold")
        result = []
        for entry in entries:
            try:
                config = await self.get_config_entry_options(entry["entry_id"])
                config["name"] = entry.get("title", "")
                result.append(config)
            except Exception:
                pass
        return result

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
    async def get_tod_helpers(self) -> list[dict[str, Any]]:
        """Get all time of day helpers with their configurations."""
        entries = await self.get_config_entries("tod")
        result = []
        for entry in entries:
            try:
                config = await self.get_config_entry_options(entry["entry_id"])
                config["name"] = entry.get("title", "")
                result.append(config)
            except Exception:
                pass
        return result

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
        """Get all entity registry entries."""
        result = await self.send_command("config/entity_registry/list")
        return result if isinstance(result, list) else []

    async def get_entity_registry_cached(self) -> list[dict[str, Any]]:
        """Get all entity registry entries, with in-memory caching.

        Results are cached for the duration of the client session.
        """
        if self._entity_registry_cache is None:
            self._entity_registry_cache = await self.get_entity_registry()
        return self._entity_registry_cache

    @logfire.instrument("Get entity registry entry: {entity_id}")
    async def get_entity_registry_entry(self, entity_id: str) -> dict[str, Any] | None:
        """Get a single entity registry entry by entity_id."""
        try:
            result = await self.send_command("config/entity_registry/get", entity_id=entity_id)
            return result if isinstance(result, dict) else None
        except Exception:
            return None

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
