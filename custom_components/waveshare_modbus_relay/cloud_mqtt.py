"""Optional MQTT mirror of the entities of one config entry, for a remote Home Assistant.

The mirror has its own MQTT client (TLS, certificate login) and does not use the
MQTT integration of the local Home Assistant, so no MQTT entities are created
locally. Entities of the config entry are announced with MQTT discovery,
states are published retained, and commands received on the command topics are
executed as ordinary Home Assistant service calls on the local entities. A
command therefore goes through the same checks as a command from the local UI
(for example, writes that are disabled in the configuration are refused).

SYNCED COPY: edit it in ha-shared/ and run ha-shared/sync.sh; do not edit the
copies inside the integrations.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import logging
import os
import re
import ssl
from typing import Any

import aiomqtt
import probatio as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.icon import async_get_icons
from homeassistant.helpers.json import json_dumps
from homeassistant.helpers.storage import Store
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

_LOGGER = logging.getLogger(__name__)

OPT_ENABLED = "mqtt_enabled"
OPT_HOST = "mqtt_host"
OPT_PORT = "mqtt_port"
OPT_CA = "mqtt_ca"
OPT_CERT = "mqtt_cert"
OPT_KEY = "mqtt_key"
OPT_VERIFY = "mqtt_verify_server"
OPT_USERNAME = "mqtt_username"
OPT_PASSWORD = "mqtt_password"
OPT_PREFIX = "mqtt_prefix"
OPT_DISCOVERY = "mqtt_discovery_prefix"
OPT_DIAGNOSTICS = "mqtt_diagnostics"

DEFAULT_PORT = 8883
DEFAULT_PREFIX = "ha_bridge"
DEFAULT_DISCOVERY = "homeassistant"

MIRRORS_KEY = "cloud_mqtt_mirrors"

# Seconds between reconnect attempts: doubles from the first value up to the second.
RECONNECT_DELAY = (1.0, 120.0)

MIRRORED_DOMAINS = frozenset(
    {"sensor", "binary_sensor", "climate", "switch", "number", "button", "select"}
)


@dataclass(frozen=True)
class MqttSettings:
    host: str
    port: int = DEFAULT_PORT
    ca: str = ""
    cert: str = ""
    key: str = ""
    verify: bool = True
    username: str = ""
    password: str = ""
    prefix: str = DEFAULT_PREFIX
    discovery_prefix: str = DEFAULT_DISCOVERY
    diagnostics: bool = False  # replicate entities of the diagnostic category

    @property
    def place(self) -> tuple[str, int, str, str]:
        """Where the entities live: changing it moves them, so the old place is cleaned."""
        return (self.host.lower(), self.port, self.prefix, self.discovery_prefix)


def settings_from_options(options: Mapping[str, Any]) -> MqttSettings | None:
    """Return the settings when the mirror is enabled and complete, else None."""
    if not options.get(OPT_ENABLED) or not options.get(OPT_HOST):
        return None
    return MqttSettings(
        host=str(options[OPT_HOST]),
        port=int(options.get(OPT_PORT, DEFAULT_PORT)),
        ca=str(options.get(OPT_CA, "")),
        cert=str(options.get(OPT_CERT, "")),
        key=str(options.get(OPT_KEY, "")),
        verify=bool(options.get(OPT_VERIFY, True)),
        username=str(options.get(OPT_USERNAME, "")),
        password=str(options.get(OPT_PASSWORD, "")),
        prefix=str(options.get(OPT_PREFIX, DEFAULT_PREFIX)).strip("/") or DEFAULT_PREFIX,
        discovery_prefix=str(options.get(OPT_DISCOVERY, DEFAULT_DISCOVERY)).strip("/")
        or DEFAULT_DISCOVERY,
        diagnostics=bool(options.get(OPT_DIAGNOSTICS, False)),
    )


def mqtt_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    """Form fields for the options flow; every integration uses the same ones."""
    text = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
    password = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
    return vol.Schema({
        vol.Required(OPT_ENABLED, default=defaults.get(OPT_ENABLED, False)): bool,
        vol.Optional(OPT_HOST, default=defaults.get(OPT_HOST, "")): text,
        vol.Optional(OPT_PORT, default=defaults.get(OPT_PORT, DEFAULT_PORT)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
        vol.Optional(OPT_CA, default=defaults.get(OPT_CA, "")): text,
        vol.Optional(OPT_CERT, default=defaults.get(OPT_CERT, "")): text,
        vol.Optional(OPT_KEY, default=defaults.get(OPT_KEY, "")): text,
        vol.Optional(OPT_VERIFY, default=defaults.get(OPT_VERIFY, True)): bool,
        vol.Optional(OPT_USERNAME, default=defaults.get(OPT_USERNAME, "")): text,
        vol.Optional(OPT_PASSWORD, default=defaults.get(OPT_PASSWORD, "")): password,
        vol.Optional(OPT_PREFIX, default=defaults.get(OPT_PREFIX, DEFAULT_PREFIX)): text,
        vol.Optional(OPT_DISCOVERY, default=defaults.get(OPT_DISCOVERY, DEFAULT_DISCOVERY)): text,
        vol.Optional(OPT_DIAGNOSTICS, default=defaults.get(OPT_DIAGNOSTICS, False)): bool,
    })


async def async_validate_mqtt(hass: HomeAssistant, options: Mapping[str, Any]) -> str | None:
    """Check the form values; return an error key or None. Disabled settings are not checked."""
    if not options.get(OPT_ENABLED):
        return None
    if not options.get(OPT_HOST):
        return "mqtt_host_required"
    for key in (OPT_CA, OPT_CERT, OPT_KEY):
        path = str(options.get(key, ""))
        if path and not await hass.async_add_executor_job(os.path.isfile, path):
            return "mqtt_file_not_found"
    if bool(options.get(OPT_CERT)) != bool(options.get(OPT_KEY)):
        return "mqtt_cert_and_key"
    settings = settings_from_options(options)
    assert settings is not None
    link = MqttLink(hass, settings, "ha_bridge_test", "ha_bridge_test/availability", announce=False)
    return await link.async_test()


class MqttOptionsFlow(OptionsFlowWithReload):
    """Options menu with the MQTT step. Subclasses add `async_step_polling`."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["polling", "mqtt"])

    async def async_step_mqtt(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if error := await async_validate_mqtt(self.hass, user_input):
                errors["base"] = error
            else:
                old = settings_from_options(self.config_entry.options)
                new = settings_from_options(user_input)
                if old is not None and (new is None or new.place != old.place):
                    # Disabled, or moved to another broker/prefix: clean up the old place.
                    # Other changes (login, certificates, diagnostics) keep the remote
                    # entities; diagnostics turned off are withdrawn at the next connection.
                    await async_withdraw(
                        self.hass, self.config_entry.entry_id, self.config_entry.domain, old
                    )
                return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="mqtt", errors=errors,
            data_schema=mqtt_schema(user_input if user_input is not None else self.config_entry.options),
        )


async def async_withdraw(
    hass: HomeAssistant, entry_id: str, namespace: str, settings: MqttSettings
) -> None:
    """Remove every retained topic of this config entry from the broker.

    This deletes the entities on the remote Home Assistant. A broker that cannot be
    reached is logged and skipped: the retained topics then stay on the broker.
    """
    store: Store[dict[str, list[str]]] = Store(hass, 1, f"{namespace}_cloud_mqtt_{entry_id}")
    topics = set((await store.async_load() or {}).get("topics", []))
    running: EntityMirror | None = hass.data.get(MIRRORS_KEY, {}).get(entry_id)
    if running is not None:
        # Stop it first, so it cannot publish again after the cleanup.
        topics |= running.topics
        await running.async_stop(say_offline=False)
    node = f"{namespace}_{entry_id}"
    topics.add(f"{settings.prefix}/{node}/availability")
    link = MqttLink(hass, settings, f"ha_bridge_clear_{node}", f"{settings.prefix}/{node}/availability",
                    announce=False)
    if error := await link.async_clear(sorted(topics)):
        _LOGGER.warning("MQTT mirror: %s; remote entities were not removed", error)
        return
    await store.async_remove()


def _build_ssl_context(settings: MqttSettings) -> ssl.SSLContext:
    """Blocking: loads the certificate files. Run it in the executor."""
    context = ssl.create_default_context(cafile=settings.ca or None)
    if not settings.verify:
        # Encrypted, and the client still logs in with its certificate, but the
        # broker's certificate is not checked (like reject_unauthorized: false).
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if settings.cert:
        context.load_cert_chain(settings.cert, settings.key or None)
    return context


def _error_key(err: Exception) -> str:
    if isinstance(err, aiomqtt.MqttCodeError) and err.rc not in (None, 0):
        return "mqtt_refused"
    return "mqtt_cannot_connect"


class MqttLink:
    """asyncio MQTT client (aiomqtt) with reconnect, ordered publishing and last-will availability."""

    def __init__(
        self,
        hass: HomeAssistant,
        settings: MqttSettings,
        client_id: str,
        availability_topic: str,
        on_connected: Callable[[], None] | None = None,
        on_message: Callable[[str, bytes, bool], None] | None = None,
        subscriptions: tuple[str, ...] = (),
        announce: bool = True,
    ) -> None:
        self.hass = hass
        self.settings = settings
        self.client_id = client_id
        self.availability_topic = availability_topic
        self._on_connected = on_connected
        self._on_message = on_message
        self._subscriptions = subscriptions
        self.announce = announce
        self.connected = False
        self._client: aiomqtt.Client | None = None
        self._queue: asyncio.Queue[tuple[str, str | bytes, bool]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._logged_down = False

    def _make_client(self, context: ssl.SSLContext) -> aiomqtt.Client:
        will = (
            aiomqtt.Will(self.availability_topic, "offline", qos=1, retain=True)
            if self.announce else None
        )
        return aiomqtt.Client(
            self.settings.host, self.settings.port,
            username=self.settings.username or None,
            password=self.settings.password or None,
            identifier=self.client_id, will=will, keepalive=60, timeout=10,
            tls_context=context,
        )

    async def _context(self) -> ssl.SSLContext:
        return await self.hass.async_add_executor_job(_build_ssl_context, self.settings)

    # --- one-shot operations (config flow, cleanup) -----------------------------

    async def async_test(self) -> str | None:
        """Connect once and return None, or an error key."""
        return await self.async_clear([])

    async def async_clear(self, topics: list[str]) -> str | None:
        """Connect, publish an empty retained payload on every topic, disconnect.

        Returns None on success, otherwise an error key.
        """
        try:
            context = await self._context()
        except (OSError, ssl.SSLError) as err:
            _LOGGER.warning("MQTT mirror: cannot load the certificate files: %s", err)
            return "mqtt_tls_error"
        try:
            async with self._make_client(context) as client:
                for topic in topics:
                    await client.publish(topic, b"", qos=1, retain=True, timeout=10)
        except aiomqtt.MqttError as err:
            _LOGGER.warning(
                "MQTT mirror: connection to %s:%s failed: %s",
                self.settings.host, self.settings.port, err,
            )
            return _error_key(err)
        return None

    # --- long-running session ---------------------------------------------------

    async def async_start(self) -> None:
        """Start the background session; it reconnects on its own."""
        context = await self._context()
        self._task = self.hass.async_create_background_task(
            self._run(context), f"MQTT mirror {self.client_id}"
        )

    async def _run(self, context: ssl.SSLContext) -> None:
        delay = RECONNECT_DELAY[0]
        while True:
            try:
                await self._session(self._make_client(context))
                delay = RECONNECT_DELAY[0]
            except aiomqtt.MqttError as err:
                if not self._logged_down:
                    _LOGGER.warning("MQTT mirror: broker %s unreachable: %s", self.settings.host, err)
                    self._logged_down = True
            except Exception:  # noqa: BLE001 - the mirror must never stop for good
                _LOGGER.exception("MQTT mirror: unexpected error, connecting again")
            finally:
                self.connected = False
                self._client = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_DELAY[1])

    async def _session(self, client: aiomqtt.Client) -> None:
        async with client:
            if self.announce:
                await client.publish(self.availability_topic, "online", qos=1, retain=True)
            for topic in self._subscriptions:
                await client.subscribe(topic, qos=1)
            if self._logged_down:
                _LOGGER.info("MQTT mirror: connected again to %s", self.settings.host)
                self._logged_down = False
            # Anything queued while offline is stale: the resync below republishes it.
            self._queue = asyncio.Queue()
            self._client = client
            self.connected = True
            if self._on_connected is not None:
                self._on_connected()
            # The sender and the receiver are watched together: when either one stops
            # (a publish that is not acknowledged in time, a lost connection) the whole
            # session ends and reconnects with a full resync. A sender that died alone
            # would leave a connection that looks alive and publishes nothing.
            sender = asyncio.create_task(self._send(client))
            receiver = asyncio.create_task(self._receive(client))
            try:
                done, _ = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in (sender, receiver):
                    task.cancel()
                await asyncio.gather(sender, receiver, return_exceptions=True)

    async def _receive(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            if self._on_message is not None:
                payload = message.payload
                raw = payload if isinstance(payload, bytes) else str(payload or "").encode()
                self._on_message(message.topic.value, raw, bool(message.retain))
        raise aiomqtt.MqttError("The connection to the broker was closed")  # pragma: no cover

    async def _send(self, client: aiomqtt.Client) -> None:
        while True:
            topic, payload, retain = await self._queue.get()
            await client.publish(topic, payload, qos=1, retain=retain)

    def publish(self, topic: str, payload: str | bytes, retain: bool = False) -> None:
        """Queue a message while connected; a full resync follows every reconnect."""
        if self.connected:
            self._queue.put_nowait((topic, payload, retain))

    async def async_stop(self) -> None:
        """Flush the queue, mark the node offline and disconnect."""
        task, self._task = self._task, None
        if task is None:
            return
        client = self._client
        if client is not None and self.connected:
            try:
                async with asyncio.timeout(5):
                    while not self._queue.empty():
                        topic, payload, retain = self._queue.get_nowait()
                        await client.publish(topic, payload, qos=1, retain=retain)
                    if self.announce:
                        await client.publish(self.availability_topic, "offline", qos=1, retain=True)
            except (aiomqtt.MqttError, TimeoutError) as err:
                _LOGGER.debug("MQTT mirror: final publish failed: %s", err)
        self.connected = False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class EntityMirror:
    """Announce, publish and accept commands for the entities of one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[Any],
        namespace: str,
        settings: MqttSettings,
        excluded_translation_keys: frozenset[str] = frozenset(),
    ) -> None:
        self.hass = hass
        self.entry = entry
        # Entities the integration keeps local (for example calibration settings).
        self.excluded = excluded_translation_keys
        node = f"{namespace}_{entry.entry_id}"
        self.node = node
        self.base = f"{settings.prefix}/{node}"
        self.settings = settings
        self.availability_topic = f"{self.base}/availability"
        self.link = MqttLink(
            hass, settings, f"ha_bridge_{node}", self.availability_topic,
            on_connected=self._resync, on_message=self._handle_message,
            subscriptions=(f"{self.base}/+/set/+",),
        )
        self._store: Store[dict[str, list[str]]] = Store(hass, 1, f"{namespace}_cloud_mqtt_{entry.entry_id}")
        self._topics: set[str] = set()  # every topic ever published retained, for withdrawal
        self._published: dict[str, str] = {}
        self._announced: dict[str, str] = {}  # registry id -> discovery topic
        self._with_state: set[str] = set()  # announced after the entity had a state
        self._icons: dict[str, Any] = {}  # icons.json of the integration: platform -> key -> icons
        self._icon_sent: dict[str, str | None] = {}  # registry id -> icon in the last announcement
        self._unsub: list[Callable[[], None]] = []

    # --- lifecycle -------------------------------------------------------------

    async def async_start(self) -> None:
        self._topics = set((await self._store.async_load() or {}).get("topics", []))
        # Icons declared by translation key live in icons.json and never appear in the
        # state, so the remote side would show the generic icon of the domain.
        icons = await async_get_icons(self.hass, "entity", integrations=[self.entry.domain])
        self._icons = icons.get(self.entry.domain) or {}
        self.hass.data.setdefault(MIRRORS_KEY, {})[self.entry.entry_id] = self
        self._unsub.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._state_changed))
        self._unsub.append(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated)
        )
        self._unsub.append(
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._device_updated)
        )
        await self.link.async_start()

    @property
    def topics(self) -> set[str]:
        """Every retained topic this mirror has published."""
        return set(self._topics)

    async def async_stop(self, say_offline: bool = True) -> None:
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()
        if self.hass.data.get(MIRRORS_KEY, {}).get(self.entry.entry_id) is not self:
            return  # already stopped
        del self.hass.data[MIRRORS_KEY][self.entry.entry_id]
        await self._store.async_save({"topics": sorted(self._topics)})
        if not say_offline:
            self.link.announce = False
        await self.link.async_stop()

    def _remember(self, *topics: str) -> None:
        if not self._topics.issuperset(topics):
            self._topics.update(topics)
            self._store.async_delay_save(lambda: {"topics": sorted(self._topics)}, 10)

    # --- registry helpers ------------------------------------------------------

    def _mirrored(self, entry: er.RegistryEntry | None) -> bool:
        """Enabled entities of this config entry, of a supported domain, not excluded;
        diagnostic entities only when the entry asks for them."""
        return (
            entry is not None
            and entry.config_entry_id == self.entry.entry_id
            and entry.domain in MIRRORED_DOMAINS
            and entry.disabled_by is None
            and entry.translation_key not in self.excluded
            and (self.settings.diagnostics or entry.entity_category is not EntityCategory.DIAGNOSTIC)
        )

    def _entries(self) -> list[er.RegistryEntry]:
        registry = er.async_get(self.hass)
        return [
            e for e in er.async_entries_for_config_entry(registry, self.entry.entry_id)
            if self._mirrored(e)
        ]

    def _entry_by_id(self, reg_id: str) -> er.RegistryEntry | None:
        entry = er.async_get(self.hass).async_get(reg_id)
        # Only mirrored entities of this config entry can be commanded.
        return entry if entry is not None and self._mirrored(entry) else None

    def _topic(self, reg_id: str, suffix: str) -> str:
        return f"{self.base}/{reg_id}/{suffix}"

    # --- publishing ------------------------------------------------------------

    @callback
    def _resync(self) -> None:
        """After (re)connecting: announce everything, publish every state, drop the rest.

        Entities disabled, removed or renamed while the mirror was not running still
        have retained topics on the broker: anything published before that does not
        belong to a current entity is cleared.
        """
        previous = self._topics
        self._topics = set()
        self._published.clear()
        self._announced.clear()
        self._with_state.clear()
        self._icon_sent.clear()
        for entry in self._entries():
            self._announce(entry)
            self._publish_state(entry)
        for topic in sorted(previous - self._topics):
            self.link.publish(topic, "", retain=True)
        self._store.async_delay_save(lambda: {"topics": sorted(self._topics)}, 10)

    def _device_info(self, entry: er.RegistryEntry) -> dict[str, Any] | None:
        if entry.device_id is None:
            return None
        devices = dr.async_get(self.hass)
        device = devices.async_get(entry.device_id)
        if not isinstance(device, dr.DeviceEntry):
            return None

        def ident(dev: dr.DeviceEntry) -> list[str]:
            return [f"{self.settings.prefix}_{d}_{i}" for d, i in sorted(dev.identifiers)]

        info: dict[str, Any] = {
            "identifiers": ident(device),
            "name": device.name_by_user or device.name,
        }
        if device.manufacturer:
            info["manufacturer"] = device.manufacturer
        if device.model:
            info["model"] = device.model
        if device.via_device_id and isinstance(
            parent := devices.async_get(device.via_device_id), dr.DeviceEntry
        ):
            parent_ids = ident(parent)
            if parent_ids:
                info["via_device"] = parent_ids[0]
        return info

    def _announce(self, entry: er.RegistryEntry) -> None:
        state = self.hass.states.get(entry.entity_id)
        caps: dict[str, Any] = {**(entry.capabilities or {}), **(dict(state.attributes) if state else {})}
        # Same identity the former Node-RED bridge used, so the remote entities keep their ids.
        unique = "ha_bridge_" + re.sub(r"[^a-zA-Z0-9_]", "_", entry.entity_id)
        topic = f"{self.settings.discovery_prefix}/{entry.domain}/{unique}/config"
        state_topic = self._topic(entry.id, "state")

        def set_topic(field: str) -> str:
            return self._topic(entry.id, f"set/{field}")

        config: dict[str, Any] = {
            "unique_id": unique,
            "default_entity_id": entry.entity_id,
            "name": entry.name or entry.original_name,
            "availability": [
                {"topic": self.availability_topic},
                {"topic": self._topic(entry.id, "availability")},
            ],
            "availability_mode": "all",
        }
        if device := self._device_info(entry):
            config["device"] = device
        if entry.entity_category is not None:
            config["entity_category"] = entry.entity_category.value
        icon = self._icon(entry)
        if icon:
            config["icon"] = icon
        device_class = entry.device_class or entry.original_device_class
        value = "{{ value_json.state }}"
        if entry.domain == "sensor":
            config.update(state_topic=state_topic, value_template=value)
            unit = entry.unit_of_measurement or caps.get("unit_of_measurement")
            if unit:
                config["unit_of_measurement"] = unit
            if caps.get("state_class"):
                config["state_class"] = caps["state_class"]
            if device_class:
                config["device_class"] = device_class
        elif entry.domain == "binary_sensor":
            config.update(state_topic=state_topic, value_template=value,
                          payload_on="on", payload_off="off")
            if device_class:
                config["device_class"] = device_class
        elif entry.domain == "switch":
            config.update(state_topic=state_topic, value_template=value, state_on="on",
                          state_off="off", command_topic=set_topic("power"),
                          payload_on="ON", payload_off="OFF")
        elif entry.domain == "number":
            config.update(state_topic=state_topic, value_template=value,
                          command_topic=set_topic("value"), mode="box")
            for key in ("min", "max", "step"):
                if key in caps:
                    config[key] = caps[key]
            if caps.get("unit_of_measurement"):
                config["unit_of_measurement"] = caps["unit_of_measurement"]
        elif entry.domain == "select":
            config.update(state_topic=state_topic, value_template=value,
                          command_topic=set_topic("option"), options=list(caps.get("options", [])))
        elif entry.domain == "button":
            config.update(command_topic=set_topic("press"), payload_press="PRESS")
        elif entry.domain == "climate":
            modes = list(caps.get("hvac_modes") or ["off"])
            config.update(
                modes=modes, temperature_unit="C",
                min_temp=caps.get("min_temp", 7), max_temp=caps.get("max_temp", 35),
                temp_step=caps.get("target_temp_step") or caps.get("target_temperature_step") or 0.5,
                mode_state_topic=state_topic, mode_state_template=value,
                mode_command_topic=set_topic("hvac_mode"),
                current_temperature_topic=state_topic,
                current_temperature_template="{{ value_json.attrs.current_temperature }}",
                temperature_state_topic=state_topic,
                temperature_state_template="{{ value_json.attrs.temperature }}",
                temperature_command_topic=set_topic("temperature"),
            )
            if caps.get("fan_modes"):
                config.update(
                    fan_modes=list(caps["fan_modes"]),
                    fan_mode_state_topic=state_topic,
                    fan_mode_state_template="{{ value_json.attrs.fan_mode }}",
                    fan_mode_command_topic=set_topic("fan_mode"),
                )
            # MQTT climate lists presets without "none", which it implies.
            if presets := [p for p in caps.get("preset_modes") or [] if p != "none"]:
                config.update(
                    preset_modes=presets,
                    preset_mode_state_topic=state_topic,
                    preset_mode_value_template="{{ value_json.attrs.preset_mode }}",
                    preset_mode_command_topic=set_topic("preset_mode"),
                )
            config.update(action_topic=state_topic, action_template="{{ value_json.attrs.hvac_action }}")
        else:  # pragma: no cover - guarded by MIRRORED_DOMAINS
            return
        previous = self._announced.get(entry.id)
        if previous is not None and previous != topic:
            self.link.publish(previous, "", retain=True)  # the entity was renamed
        self._announced[entry.id] = topic
        self._icon_sent[entry.id] = icon
        self._remember(topic, state_topic, self._topic(entry.id, "availability"))
        if state is not None:
            self._with_state.add(entry.id)
        self.link.publish(topic, json.dumps(config), retain=True)

    def _icon(self, entry: er.RegistryEntry) -> str | None:
        """The icon the local UI shows: the user's choice, the entity's own, or icons.json.

        MQTT discovery has a single static icon, so an icon that depends on the state
        (icons.json "state") is announced again when it changes.
        """
        if entry.icon:
            return entry.icon
        state = self.hass.states.get(entry.entity_id)
        if state is not None and isinstance(icon := state.attributes.get("icon"), str):
            return icon
        if entry.original_icon:
            return entry.original_icon
        spec = self._icons.get(entry.domain, {}).get(entry.translation_key or "", {})
        if state is not None and (icon := spec.get("state", {}).get(state.state)):
            return str(icon)
        default = spec.get("default")
        return str(default) if default else None

    def _state_payload(self, entry: er.RegistryEntry) -> tuple[str, str]:
        """Return the JSON state payload and the entity availability."""
        state = self.hass.states.get(entry.entity_id)
        if state is None or state.state == STATE_UNAVAILABLE:
            return json.dumps({"state": None, "attrs": {}}), "offline"
        value = None if state.state == STATE_UNKNOWN else state.state
        attrs: dict[str, Any] = {}
        if entry.domain in ("climate", "number", "select"):
            attrs = dict(state.attributes)
        return json_dumps({"state": value, "attrs": attrs}), "online"

    def _publish_state(self, entry: er.RegistryEntry) -> None:
        payload, availability = self._state_payload(entry)
        if self._published.get(entry.id) == payload + availability:
            return
        self._published[entry.id] = payload + availability
        self.link.publish(self._topic(entry.id, "availability"), availability, retain=True)
        if entry.domain != "button":
            self.link.publish(self._topic(entry.id, "state"), payload, retain=True)

    @callback
    def _state_changed(self, event: Event[Any]) -> None:
        entity_id = event.data["entity_id"]
        if entity_id.split(".", 1)[0] not in MIRRORED_DOMAINS or not self.link.connected:
            return
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is not None and self._mirrored(entry):
            if entry.id not in self._with_state or self._icon(entry) != self._icon_sent.get(entry.id):
                # Capabilities are complete only once a state exists; some icons follow the state.
                self._announce(entry)
            self._publish_state(entry)

    @callback
    def _registry_updated(self, event: Event[Any]) -> None:
        reg = er.async_get(self.hass)
        entity_id = event.data.get("entity_id")
        action = event.data["action"]
        if action == "remove":
            self._withdraw_missing()
            return
        entry = reg.async_get(entity_id) if entity_id else None
        if entry is None or entry.config_entry_id != self.entry.entry_id:
            return
        if not self.link.connected:
            return
        if not self._mirrored(entry):
            self._withdraw_missing()  # disabled, or no longer mirrored
            return
        self._announce(entry)
        self._published.pop(entry.id, None)
        self._publish_state(entry)

    @callback
    def _device_updated(self, event: Event[Any]) -> None:
        """A renamed device (or new manufacturer/model) is announced again with its entities."""
        if event.data["action"] != "update" or not self.link.connected:
            return
        device_id = event.data["device_id"]
        for entry in self._entries():
            if entry.device_id == device_id:
                self._announce(entry)

    def _withdraw_missing(self) -> None:
        """Delete the announcement of entities that were removed or disabled."""
        live = {entry.id for entry in self._entries()}
        for reg_id, topic in list(self._announced.items()):
            if reg_id not in live:
                self.link.publish(topic, "", retain=True)
                self.link.publish(self._topic(reg_id, "state"), "", retain=True)
                self.link.publish(self._topic(reg_id, "availability"), "", retain=True)
                del self._announced[reg_id]
                self._icon_sent.pop(reg_id, None)
                self._with_state.discard(reg_id)
                self._published.pop(reg_id, None)

    # --- commands --------------------------------------------------------------

    @callback
    def _handle_message(self, topic: str, payload: bytes, retained: bool) -> None:
        if retained:
            return  # a retained command would be replayed after every reconnect
        parts = topic.removeprefix(self.base + "/").split("/")
        if len(parts) != 3 or parts[1] != "set":
            return
        entry = self._entry_by_id(parts[0])
        if entry is None:
            _LOGGER.warning("Command for unknown entity %s ignored", parts[0])
            return
        self.hass.async_create_task(self._run_command(entry, parts[2], payload.decode(errors="replace").strip()))

    async def _run_command(self, entry: er.RegistryEntry, field: str, payload: str) -> None:
        call: tuple[str, str, dict[str, Any]] | None = None
        entity = {"entity_id": entry.entity_id}
        try:
            match (entry.domain, field):
                case ("switch", "power") if payload in ("ON", "OFF"):
                    call = ("switch", "turn_on" if payload == "ON" else "turn_off", entity)
                case ("number", "value"):
                    call = ("number", "set_value", {**entity, "value": float(payload)})
                case ("select", "option"):
                    call = ("select", "select_option", {**entity, "option": payload})
                case ("button", "press") if payload == "PRESS":
                    call = ("button", "press", entity)
                case ("climate", "temperature"):
                    call = ("climate", "set_temperature", {**entity, "temperature": float(payload)})
                case ("climate", "hvac_mode"):
                    call = ("climate", "set_hvac_mode", {**entity, "hvac_mode": payload})
                case ("climate", "fan_mode"):
                    call = ("climate", "set_fan_mode", {**entity, "fan_mode": payload})
                case ("climate", "preset_mode"):
                    call = ("climate", "set_preset_mode", {**entity, "preset_mode": payload})
        except ValueError:
            call = None
        if call is None:
            _LOGGER.warning("Invalid command %s/%s=%r ignored", entry.entity_id, field, payload)
            return
        domain, service, data = call
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except Exception as err:  # noqa: BLE001 - a refused command must not stop the mirror
            _LOGGER.warning("Command %s.%s on %s failed: %s", domain, service, entry.entity_id, err)
        # Refresh the remote state even when nothing changed (for example a refused command).
        self._published.pop(entry.id, None)
        self._publish_state(entry)
