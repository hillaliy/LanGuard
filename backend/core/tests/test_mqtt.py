import json
import time

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from core.integrations.mqtt import Publisher, build_messages
from core.models import Device, MqttSettings

from .fake_mqtt_broker import FakeBroker


def device(number, **fields):
    values = {"name": f"Device {number}", "mac": f"02:00:00:00:00:{number:02x}",
              "ip": f"192.168.1.{number}", "known": True}
    values.update(fields)
    return Device.objects.create(**values)


class MqttMessageTests(TestCase):
    def messages(self, **fields):
        return build_messages(MqttSettings(**fields))

    def test_only_known_active_devices_are_published_without_addresses(self):
        phone = device(1, name="Phone", room="Office")
        device(2, known=False)
        device(3, archived=True)
        messages = self.messages()

        base = f"languard/devices/{phone.pk}"
        self.assertEqual(messages[f"{base}/state"], "home")
        attributes = json.loads(messages[f"{base}/attributes"])
        self.assertEqual(attributes["room"], "Office")
        self.assertNotIn("ip", attributes)
        self.assertNotIn("mac", attributes)
        config = json.loads(messages[f"homeassistant/device_tracker/languard_device_{phone.pk}/config"])
        self.assertEqual(config["name"], "Phone")
        self.assertEqual(config["state_topic"], f"{base}/state")
        self.assertEqual(config["availability_topic"], "languard/status")
        self.assertEqual(len(messages), 4)
        self.assertNotIn("192.168.1.", "".join(messages.values()))

    def test_addresses_and_discovery_are_optional(self):
        phone = device(1, online=False, status=Device.Status.OFFLINE)
        messages = self.messages(include_addresses=True, discovery=False, topic_prefix="home/net")

        self.assertEqual(messages[f"home/net/devices/{phone.pk}/state"], "not_home")
        attributes = json.loads(messages[f"home/net/devices/{phone.pk}/attributes"])
        self.assertEqual((attributes["ip"], attributes["mac"]), (phone.ip, phone.mac))
        self.assertFalse(any("/config" in topic for topic in messages))

    def test_a_merged_interface_keeps_its_device_home(self):
        laptop = device(1, online=False, status=Device.Status.OFFLINE)
        device(2, merged_into=laptop, known=False)
        messages = self.messages()

        self.assertEqual(messages[f"languard/devices/{laptop.pk}/state"], "home")
        self.assertEqual(sum(topic.endswith("/state") for topic in messages), 1)


class MqttPublisherTests(TestCase):
    def setUp(self):
        self.broker = FakeBroker()
        self.addCleanup(self.broker.stop)
        MqttSettings.objects.create(enabled=True, host="127.0.0.1", port=self.broker.port)
        self.publisher = Publisher()
        self.addCleanup(self.publisher.close)
        self.phone = device(1, name="Phone")
        self.state_topic = f"languard/devices/{self.phone.pk}/state"

    def test_publishes_retained_messages_and_then_only_changes(self):
        self.publisher.run_once()
        self.assertEqual(self.broker.retained["languard/status"], "online")
        self.assertEqual(self.broker.retained[self.state_topic], "home")
        self.assertTrue(all(retain for _, _, retain in self.broker.published))
        state = MqttSettings.load()
        self.assertEqual(sorted(self.broker.retained), state.published_topics)
        self.assertIsNotNone(state.last_publish_at)

        self.broker.published.clear()
        self.publisher.run_once()
        self.assertEqual(self.broker.published, [])
        Device.objects.filter(pk=self.phone.pk).update(online=False)
        self.publisher.run_once()
        self.assertEqual(self.broker.published, [(self.state_topic, "not_home", True)])

    def test_a_device_that_stops_being_known_is_removed(self):
        self.publisher.run_once()
        Device.objects.filter(pk=self.phone.pk).update(known=False)
        self.publisher.run_once()

        self.assertEqual(self.broker.retained, {"languard/status": "online"})
        self.assertEqual(MqttSettings.load().published_topics, ["languard/status"])

    def test_disabling_clears_the_broker(self):
        self.publisher.run_once()
        MqttSettings.objects.update(enabled=False)
        self.publisher.run_once()

        self.assertEqual(self.broker.retained, {})
        self.assertEqual(MqttSettings.load().published_topics, [])

    def test_topics_are_cleared_after_a_restart_with_a_new_prefix(self):
        self.publisher.run_once()
        self.publisher.close()
        MqttSettings.objects.update(topic_prefix="other")
        restarted = Publisher()
        self.addCleanup(restarted.close)
        restarted.run_once()

        self.assertNotIn(self.state_topic, self.broker.retained)
        self.assertEqual(self.broker.retained[f"other/devices/{self.phone.pk}/state"], "home")

    def test_republish_request_and_home_assistant_restart_send_everything(self):
        self.publisher.run_once()
        total = len(self.broker.published)

        MqttSettings.objects.update(resync_requested_at=timezone.now())
        self.publisher.run_once()
        self.assertEqual(len(self.broker.published), total * 2)

        self.broker.send("homeassistant/status", "online")
        self.assertTrue(self.publisher.connection.resync.wait(3))
        self.publisher.run_once()
        self.assertEqual(len(self.broker.published), total * 3)

    def test_closing_announces_offline(self):
        self.publisher.run_once()
        self.publisher.close()
        deadline = time.monotonic() + 3
        while self.broker.retained["languard/status"] != "offline" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.broker.retained["languard/status"], "offline")

    def test_a_refused_connection_is_reported_and_recovers(self):
        self.broker.return_code = 5
        with self.assertLogs("core.integrations.mqtt", "WARNING"):
            self.publisher.run_once()
        self.assertIn("refused", MqttSettings.load().last_error)

        self.broker.return_code = 0
        self.publisher.close()
        self.publisher.run_once()
        self.assertEqual(MqttSettings.load().last_error, "")


class MqttApiTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(User.objects.create_user("admin", password="x", is_staff=True))
        self.payload = {
            "enabled": True, "host": "broker.lan", "port": 1883, "tls": True, "verify_ssl": True,
            "username": "languard", "password": "secret", "topic_prefix": "languard",
            "discovery": True, "discovery_prefix": "homeassistant", "include_addresses": False,
        }

    def put(self, **changes):
        return self.client.put(reverse("mqtt-settings"), {**self.payload, **changes}, format="json")

    def test_password_is_write_only_and_kept(self):
        self.assertEqual(self.put().status_code, 200)
        response = self.put(password="", include_addresses=True)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["data"]["has_password"])
        self.assertNotIn("password", response.data["data"])
        self.assertNotIn("secret", json.dumps(self.client.get(reverse("mqtt-settings")).data))
        self.assertEqual(MqttSettings.load().password, "secret")

    def test_saved_password_is_not_sent_somewhere_new_or_less_protected(self):
        self.put()
        for change in ({"host": "other.lan"}, {"port": 1}, {"username": "x"}, {"tls": False},
                       {"verify_ssl": False}):
            with self.subTest(change):
                self.assertEqual(self.put(password="", **change).status_code, 400)
                body = {key: self.payload[key] for key in ("host", "port", "tls", "verify_ssl", "username")}
                response = self.client.post(reverse("test-mqtt"), {**body, **change}, format="json")
                self.assertEqual(response.status_code, 400)

    def test_invalid_values_are_rejected(self):
        for change in ({"host": ""}, {"host": "mqtt://broker"}, {"topic_prefix": "a/#"},
                       {"discovery_prefix": "/x"}, {"port": 0}):
            with self.subTest(change):
                self.assertEqual(self.put(**change).status_code, 400)

    def test_connection_test_uses_the_broker_without_publishing(self):
        broker = FakeBroker()
        self.addCleanup(broker.stop)
        body = {"host": "127.0.0.1", "port": broker.port, "tls": False, "verify_ssl": True, "username": ""}

        self.assertEqual(self.client.post(reverse("test-mqtt"), body, format="json").status_code, 200)
        self.assertEqual(broker.published, [])
        broker.return_code = 5
        self.assertEqual(self.client.post(reverse("test-mqtt"), body, format="json").status_code, 502)

    def test_republish_needs_publishing_enabled(self):
        self.assertEqual(self.client.post(reverse("republish-mqtt")).status_code, 400)
        self.put()
        self.assertEqual(self.client.post(reverse("republish-mqtt")).status_code, 200)
        self.assertIsNotNone(MqttSettings.load().resync_requested_at)

    def test_only_admins_have_access(self):
        self.client.force_authenticate(User.objects.create_user("viewer", password="x"))
        self.assertEqual(self.client.get(reverse("mqtt-settings")).status_code, 403)
        self.assertEqual(self.put().status_code, 403)
        self.assertEqual(self.client.post(reverse("republish-mqtt")).status_code, 403)
