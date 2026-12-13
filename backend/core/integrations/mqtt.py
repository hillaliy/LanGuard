"""Publish the presence of known devices to MQTT, with Home Assistant discovery."""

import json
import logging
import re
import secrets
import ssl
import threading
import time

import paho.mqtt.client as mqtt
from django.db.models import Prefetch
from django.utils import timezone

from ..database_writes import serialized_database_write
from ..datetime_utils import utc_isoformat
from ..models import Device, MqttSettings


LOGGER = logging.getLogger(__name__)
CONNECT_TIMEOUT = 5
PUBLISH_TIMEOUT = 15
UNREACHABLE = "Could not connect to the MQTT broker."
REFUSED = "The MQTT broker refused the connection. Check the username and password."
NOT_DELIVERED = "The MQTT broker did not confirm every message."


class MqttError(Exception):
    pass


def availability_topic(config):
    return f"{config.topic_prefix}/status"


def _device_name(device):
    if device.name and device.name != "Device":
        return device.name
    return device.hostname or f"Device {device.pk}"


def build_messages(config):
    """Return every retained topic and payload that should exist on the broker."""
    messages = {availability_topic(config): "online"}
    # Keeps the entities of two LanGuard instances on one broker apart.
    instance = re.sub(r"[^a-z0-9]+", "_", config.topic_prefix.lower()).strip("_") or "languard"
    devices = Device.objects.filter(
        known=True, archived=False, merged_into__isnull=True,
    ).prefetch_related(Prefetch("merged_interfaces", Device.objects.filter(archived=False)))
    for device in devices:
        interfaces = [device, *device.merged_interfaces.all()]
        online = any(interface.online for interface in interfaces)
        current = max(interfaces, key=lambda item: (item.online, item.lastseen))
        base = f"{config.topic_prefix}/devices/{device.pk}"
        attributes = {
            "status": current.status,
            "last_seen": utc_isoformat(max(item.lastseen for item in interfaces)),
            "role": device.role,
            "room": device.room,
        }
        if config.include_addresses:
            attributes.update(ip=current.ip, mac=current.mac)
        messages[f"{base}/state"] = "home" if online else "not_home"
        messages[f"{base}/attributes"] = json.dumps(attributes, sort_keys=True)
        if not config.discovery:
            continue
        unique_id = f"{instance}_device_{device.pk}"
        messages[f"{config.discovery_prefix}/device_tracker/{unique_id}/config"] = json.dumps({
            "name": _device_name(device),
            "unique_id": unique_id,
            "state_topic": f"{base}/state",
            "payload_home": "home",
            "payload_not_home": "not_home",
            "json_attributes_topic": f"{base}/attributes",
            "availability_topic": availability_topic(config),
            "source_type": "router",
            "device": {"identifiers": [instance], "name": "LanGuard", "manufacturer": "LanGuard"},
        }, sort_keys=True)
    return messages


def connection_signature(config):
    return (config.host, config.port, config.tls, config.verify_ssl, config.username,
            config.password, config.topic_prefix, config.discovery_prefix)


class Connection:
    """One broker connection. paho reconnects it in the background."""

    def __init__(self, config, *, announce=True):
        self.connected = threading.Event()
        self.answered = threading.Event()
        # Set on every (re)connect and when Home Assistant restarts.
        self.resync = threading.Event()
        self.error = ""
        self.availability = availability_topic(config) if announce else ""
        self.birth_topic = f"{config.discovery_prefix}/status"
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"languard-{secrets.token_hex(4)}",
        )
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.connect_timeout = CONNECT_TIMEOUT
        if config.username:
            self.client.username_pw_set(config.username, config.password or None)
        if config.tls:
            self.client.tls_set(cert_reqs=ssl.CERT_REQUIRED if config.verify_ssl else ssl.CERT_NONE)
            self.client.tls_insecure_set(not config.verify_ssl)
        if self.availability:
            self.client.will_set(self.availability, "offline", qos=1, retain=True)
        try:
            self.client.connect_async(config.host, config.port, keepalive=60)
            self.client.loop_start()
        except (OSError, ValueError):
            raise MqttError(UNREACHABLE) from None

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            self.error = REFUSED
        else:
            self.error = ""
            self.connected.set()
            self.resync.set()
            if self.availability:
                client.subscribe(self.birth_topic)
        self.answered.set()

    def _on_connect_fail(self, client, userdata):
        self.error = UNREACHABLE
        self.answered.set()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected.clear()
        if reason_code.is_failure:
            self.error = self.error or UNREACHABLE

    def _on_message(self, client, userdata, message):
        if message.topic == self.birth_topic and message.payload == b"online":
            self.resync.set()

    def wait(self):
        self.answered.wait(CONNECT_TIMEOUT)
        if not self.connected.is_set():
            raise MqttError(self.error or UNREACHABLE)

    def publish(self, messages):
        try:
            pending = [self.client.publish(topic, payload, qos=1, retain=True)
                       for topic, payload in messages.items()]
            deadline = time.monotonic() + PUBLISH_TIMEOUT
            for info in pending:
                info.wait_for_publish(max(0, deadline - time.monotonic()))
                if not info.is_published():
                    raise MqttError(NOT_DELIVERED)
        except (RuntimeError, ValueError):
            raise MqttError(NOT_DELIVERED) from None

    def close(self):
        if self.availability and self.connected.is_set():
            try:
                self.publish({self.availability: "offline"})
            except MqttError:
                pass
        self.client.disconnect()
        self.client.loop_stop()


def test_broker(config):
    connection = Connection(config, announce=False)
    try:
        connection.wait()
    finally:
        connection.close()


def _save_state(**fields):
    with serialized_database_write():
        MqttSettings.objects.filter(singleton_key=1).update(**fields)


class Publisher:
    """Keeps the broker in step with the inventory. Run by the scheduler."""

    def __init__(self):
        self.connection = None
        self.signature = None
        self.sent = {}
        self.resync_seen = None

    def close(self):
        if self.connection:
            self.connection.close()
        self.connection = self.signature = None
        self.sent = {}

    def run_once(self):
        config = MqttSettings.load()
        try:
            if config.enabled and config.host:
                self._sync(config)
            else:
                self.close()
                self._remove_all(config)
        except MqttError as exc:
            if str(exc) != config.last_error:
                LOGGER.warning("MQTT publishing failed: %s", exc)
                _save_state(last_error=str(exc))

    def _sync(self, config):
        signature = connection_signature(config)
        if signature != self.signature:
            self.close()
            self.connection = Connection(config)
            self.signature = signature
        self.connection.wait()
        if self.connection.resync.is_set() or config.resync_requested_at != self.resync_seen:
            self.connection.resync.clear()
            self.resync_seen = config.resync_requested_at
            self.sent = {}

        desired = build_messages(config)
        removed = {topic: "" for topic in set(config.published_topics) - set(desired)}
        changed = {topic: payload for topic, payload in desired.items()
                   if self.sent.get(topic) != payload}
        if not removed and not changed:
            if config.last_error:
                _save_state(last_error="")
            return
        # Recorded first, so an interrupted publish cannot leave unknown retained topics.
        tracked = sorted(set(config.published_topics) | set(desired))
        if tracked != config.published_topics:
            _save_state(published_topics=tracked)
        self.connection.publish({**removed, **changed})
        self.sent = desired
        _save_state(published_topics=sorted(desired), last_publish_at=timezone.now(), last_error="")

    def _remove_all(self, config):
        """Clear retained topics after publishing is turned off."""
        if not (config.published_topics and config.host):
            return
        connection = Connection(config, announce=False)
        try:
            connection.wait()
            connection.publish({topic: "" for topic in config.published_topics})
        finally:
            connection.close()
        _save_state(published_topics=[], last_error="")
