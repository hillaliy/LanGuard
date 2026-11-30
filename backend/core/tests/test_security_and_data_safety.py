import tempfile
import threading
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import OperationalError
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from backend.settings import resolve_secret_key

from ..database_writes import (
    _PROCESS_WRITE_LOCK,
    integration_sync_lock,
    serialized_database_write,
)
from ..datetime_utils import utc_isoformat
from ..integrations import asuswrt, dhcp
from ..integrations.pihole import _sync_dhcp_leases as sync_pihole_leases
from ..integrations.technitium import _sync_dhcp_leases as sync_technitium_leases
from ..management.commands import run_scheduler
from ..models import AppSettings, Device, NetworkEvent, NotificationDelivery
from ..notifications import quiet_hours_active, retry_failed_notifications
from ..scanning.discovery import ssdp_metadata_from_response

PASSWORD = "correct-horse-battery"


class TimeTests(TestCase):
    def test_stored_timestamps_are_utc_whatever_the_display_timezone(self):
        self.assertEqual(settings.TIME_ZONE, "UTC")
        difference = datetime.fromisoformat(utc_isoformat(timezone.now())[:-1]) - timezone.now()
        self.assertLess(abs(difference.total_seconds()), 5)

    @override_settings(DEFAULT_APP_TIME_ZONE="Asia/Jerusalem")
    def test_environment_timezone_seeds_the_display_timezone(self):
        self.assertEqual(AppSettings.load().time_zone, "Asia/Jerusalem")

    def test_quiet_hours_use_the_display_timezone(self):
        config = AppSettings(
            time_zone="Asia/Jerusalem",
            notification_quiet_hours_enabled=True,
            notification_quiet_hours_start="22:00",
            notification_quiet_hours_end="07:00",
            notification_quiet_hours_days=["mon", "sun"],
        )

        # Stored UTC 21:00 is 23:00 in Jerusalem; 06:00 is 08:00.
        self.assertTrue(quiet_hours_active(config, now=datetime(2026, 11, 30, 21)))
        self.assertFalse(quiet_hours_active(config, now=datetime(2026, 11, 30, 6)))

    @patch("core.notifications.send_discord")
    def test_retries_wait_until_quiet_hours_end(self, send):
        config = AppSettings.load()
        config.discord_enabled = True
        config.discord_webhook = "https://discord.example/webhook"
        config.notify_new_devices = True
        config.save()
        device = Device.objects.create(name="Camera", ip="192.168.1.5", mac="02:00:00:00:00:05")
        event = NetworkEvent.objects.create(
            device=device, event_type=NetworkEvent.EventType.NEW_DEVICE, message="new")
        delivery = NotificationDelivery.objects.create(
            event=event, channel="discord", status="failed", attempts=1)

        with patch("core.notifications.quiet_hours_active", return_value=True):
            self.assertEqual(retry_failed_notifications(), [])
        send.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts), ("failed", 1))

        retry_failed_notifications()
        send.assert_called_once()


class ImportSafetyTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_superuser("admin", password=PASSWORD))

    def post(self, payload, path=""):
        return self.client.post(f"/api/v1/devices/import/{path}", payload, format="json")

    def curated(self, **values):
        return Device.objects.create(**{
            "name": "Front door camera", "ip": "192.168.1.10", "mac": "00:11:22:33:44:55",
            "known": True, "icon": "security-camera", "hostname": "door-cam",
            "vendor": "Reolink", "comments": "Under warranty", "room": "Hall", **values,
        })

    def profile(self, device):
        device.refresh_from_db()
        return (device.name, device.known, device.icon, device.hostname, device.vendor,
                device.comments, device.room, device.online)

    def test_missing_fields_keep_the_saved_profile(self):
        sources = {
            "": [{"mac": "00:11:22:33:44:55", "ip": "192.168.1.10"}],
            "watchyourlan/": [{"Mac": "00:11:22:33:44:55", "IP": "192.168.1.10",
                               "Name": "", "DNS": "", "Hw": ""}],
            "netalertx/": {"content": "devMac,devLastIP,devName,devComments,devVendor,devLocation\n"
                                      "00:11:22:33:44:55,192.168.1.10,,,,\n"},
        }
        device = self.curated()
        expected = self.profile(device)
        for path, payload in sources.items():
            with self.subTest(path=path):
                self.assertEqual(self.post(payload, path).status_code, 200)
                self.assertEqual(self.profile(device), expected)

    def test_supplied_fields_are_still_updated(self):
        device = self.curated()

        self.post([{"mac": device.mac, "ip": device.ip, "name": "Door", "known": False, "comments": ""}])

        device.refresh_from_db()
        self.assertEqual((device.name, device.known, device.comments, device.icon),
                         ("Door", False, "", "security-camera"))

    def test_visitor_flag_alone_marks_an_unknown_device_known(self):
        device = self.curated(known=False)

        response = self.post([{"mac": device.mac, "ip": device.ip, "is_visitor": True}])

        self.assertEqual(response.status_code, 200)
        device.refresh_from_db()
        self.assertEqual((device.known, device.is_visitor), (True, True))

    def test_switched_off_known_device_keeps_its_record(self):
        device = self.curated(online=False, status=Device.Status.OFFLINE)

        response = self.post([{"mac": "00:11:22:33:44:77", "ip": device.ip}])

        self.assertEqual(response.data["data"]["removed_duplicates"], 0)
        self.assertTrue(Device.objects.filter(pk=device.pk).exists())

    def test_merged_devices_are_kept_and_do_not_fail_the_import(self):
        root = self.curated(known=False, online=False, status=Device.Status.OFFLINE)
        child = Device.objects.create(
            name="Wi-Fi", ip="192.168.1.11", mac="00:11:22:33:44:99", merged_into=root)

        response = self.post([
            {"mac": "00:11:22:33:45:00", "ip": root.ip},
            {"mac": "00:11:22:33:45:01", "ip": child.ip},
        ])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["created"], 2)
        self.assertEqual(Device.objects.filter(pk__in=[root.pk, child.pk]).count(), 2)


class AccountSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user("admin", password=PASSWORD, is_staff=True)
        self.client = APIClient()

    def login(self, password, **extra):
        return self.client.post(
            "/api/v1/login/", {"username": "admin", "password": password}, format="json", **extra)

    def test_weak_passwords_are_rejected(self):
        self.client.force_authenticate(self.user)

        created = self.client.post(
            "/api/v1/users/",
            {"username": "viewer", "password": "1", "password_confirm": "1"}, format="json")
        updated = self.client.put(
            f"/api/v1/users/?id={self.user.id}",
            {"password": "password", "password_confirm": "password"}, format="json")

        self.assertEqual((created.status_code, updated.status_code), (400, 400))
        self.assertFalse(User.objects.filter(username="viewer").exists())

    def test_first_account_needs_a_strong_password(self):
        self.user.delete()

        response = self.client.post(
            "/api/v1/register/",
            {"username": "admin", "password": "1", "password_confirm": "1"}, format="json")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.exists())

    def test_changing_own_password_rotates_the_token(self):
        old = self.login(PASSWORD).data["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {old}")

        response = self.client.put(
            f"/api/v1/users/?id={self.user.id}",
            {"password": "another-long-secret", "password_confirm": "another-long-secret"},
            format="json")

        new = response.data["data"]["token"]
        self.assertNotEqual(new, old)
        self.assertEqual(self.client.get("/api/v1/users/").status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {new}")
        self.assertEqual(self.client.get("/api/v1/users/").status_code, 200)

    def test_admin_changing_another_password_revokes_their_token(self):
        viewer = User.objects.create_user("viewer", password=PASSWORD)
        Token.objects.create(user=viewer)
        self.client.force_authenticate(self.user)

        response = self.client.put(
            f"/api/v1/users/?id={viewer.id}",
            {"password": "another-long-secret", "password_confirm": "another-long-secret"},
            format="json")

        self.assertNotIn("token", response.data["data"])
        self.assertFalse(Token.objects.filter(user=viewer).exists())

    def test_profile_edits_keep_the_token(self):
        token = Token.objects.create(user=self.user)

        self.user.first_name = "Alex"
        self.user.save()

        self.assertTrue(Token.objects.filter(pk=token.pk).exists())

    @override_settings(LOGIN_MAX_FAILURES=3)
    def test_repeated_failures_block_that_client_only(self):
        for _ in range(3):
            self.assertEqual(self.login("wrong").status_code, 401)

        self.assertEqual(self.login(PASSWORD).status_code, 429)
        self.assertEqual(self.login(PASSWORD, REMOTE_ADDR="192.168.1.77").status_code, 200)
        # Django admin signs in through the same backend.
        request = RequestFactory().post("/admin/login/")
        self.assertIsNone(authenticate(request, username="admin", password=PASSWORD))

    @override_settings(LOGIN_MAX_FAILURES=1)
    def test_forwarded_address_is_trusted_only_from_the_local_proxy(self):
        self.login("wrong", REMOTE_ADDR="192.168.1.77", HTTP_X_FORWARDED_FOR="10.0.0.1")
        spoofed = self.login(PASSWORD, REMOTE_ADDR="192.168.1.77", HTTP_X_FORWARDED_FOR="10.0.0.2")
        self.assertEqual(spoofed.status_code, 429)

        self.login("wrong", HTTP_X_FORWARDED_FOR="192.168.1.80")
        other = self.login(PASSWORD, HTTP_X_FORWARDED_FOR="192.168.1.81")
        self.assertEqual(other.status_code, 200)

    def test_non_numeric_device_id_is_a_validation_error(self):
        self.client.force_authenticate(self.user)

        for path in ("device/", "device/web-interface/", "device/dns-activity/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(f"/api/v1/{path}?id=abc").status_code, 400)
        self.assertEqual(self.client.delete("/api/v1/device/?id=abc").status_code, 400)


class SecretKeyTests(SimpleTestCase):
    def test_published_key_is_replaced_with_a_persistent_private_one(self):
        published = "change-this-to-a-long-random-secret"
        with tempfile.TemporaryDirectory() as directory, patch("sys.stderr"):
            database = Path(directory) / "db.sqlite3"
            first = resolve_secret_key("production", published, database)
            second = resolve_secret_key("production", published, database)

            self.assertEqual(first, second)
            self.assertNotEqual(first, published)
            self.assertGreaterEqual(len(first), 50)
            self.assertEqual([path.name for path in Path(directory).iterdir()], [".secret_key"])

    def test_custom_and_development_keys_are_unchanged(self):
        self.assertEqual(resolve_secret_key("production", "my-own-key", "/nowhere/db"), "my-own-key")
        self.assertEqual(
            resolve_secret_key("development", "change-this-to-a-long-random-secret", "/nowhere/db"),
            "change-this-to-a-long-random-secret")


class SsdpTests(SimpleTestCase):
    def response(self, location):
        return f"HTTP/1.1 200 OK\r\nLOCATION: {location}\r\n\r\n".encode()

    @patch("core.scanning.discovery.requests.get")
    def test_only_the_replying_device_is_contacted_without_redirects(self, get):
        get.return_value = Mock(text="<friendlyName>TV</friendlyName>")

        for location in ("http://127.0.0.1/d.xml", "file:///etc/passwd", "/relative.xml"):
            self.assertEqual(ssdp_metadata_from_response(self.response(location), "192.168.1.9"), {})
        get.assert_not_called()

        ssdp_metadata_from_response(self.response("http://192.168.1.9/d.xml"), "192.168.1.9")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])


class SchedulerThreadTests(SimpleTestCase):
    @patch.object(run_scheduler, "close_old_connections")
    @patch.object(run_scheduler.AppSettings, "load", side_effect=OperationalError("database is locked"))
    def test_settings_failure_is_reported_instead_of_raised(self, *mocks):
        with self.assertLogs(run_scheduler.LOGGER, level="ERROR"):
            self.assertIsNone(run_scheduler.read_worker_settings("Pi-hole", lambda config: 1))

    @override_settings(SCHEDULER_SCHEDULE_POLL_SECONDS=1)
    @patch.object(run_scheduler, "close_old_connections")
    @patch.object(run_scheduler, "load_scan_schedule", side_effect=OperationalError("database is locked"))
    def test_schedule_failure_does_not_stop_the_scheduler(self, load, close):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = [False, True]

        with self.assertLogs(run_scheduler.LOGGER, level="ERROR"):
            self.assertFalse(run_scheduler.wait_for_next_scheduled_scan(stop, timezone.now()))

        self.assertEqual(load.call_count, 2)


class IntegrationLockTests(TestCase):
    def write_lock_is_free(self, observed, result):
        def fetch(*args, **kwargs):
            observed.append(not _PROCESS_WRITE_LOCK.locked())
            return result

        return fetch

    def test_dhcp_source_is_read_without_the_write_lock(self):
        config = AppSettings.load()
        config.dhcp_enabled, config.dhcp_lease_file = True, "leases"
        config.save()
        observed = []

        with patch.object(dhcp, "inspect_lease_source", side_effect=self.write_lock_is_free(
                observed, ([], {}, timezone.now()))):
            dhcp.sync_dhcp()

        self.assertEqual(observed, [True])

    def test_router_is_queried_without_the_write_lock(self):
        config = AppSettings.load()
        config.asuswrt_enabled = True
        config.save()
        observed = []

        with patch.object(asuswrt, "inspect_asuswrt", side_effect=self.write_lock_is_free(
                observed, ([], {"model": ""}))):
            asuswrt.sync_asuswrt()

        self.assertEqual(observed, [True])

    def test_one_integration_syncs_at_a_time(self):
        order = []
        started = threading.Event()

        def second():
            started.set()
            with integration_sync_lock("pihole"):
                order.append("second")

        with integration_sync_lock("pihole"):
            thread = threading.Thread(target=second)
            thread.start()
            started.wait(timeout=2)
            thread.join(timeout=0.1)
            order.append("first")
            # Other integrations and database writers are not blocked.
            with integration_sync_lock("adguard"), serialized_database_write(timeout=0):
                pass
        thread.join(timeout=2)

        self.assertEqual(order, ["first", "second"])

    def test_stale_dns_leases_do_not_replace_a_newer_address(self):
        requested = timezone.now()
        device = Device.objects.create(
            name="Phone", ip="192.168.1.30", mac="02:00:00:00:00:30", lastseen=timezone.now())
        for sync, lease in (
            (sync_pihole_leases, {"hwaddr": device.mac, "ip": "192.168.1.31"}),
            (sync_technitium_leases, {"hardwareAddress": device.mac, "address": "192.168.1.31"}),
        ):
            with self.subTest(sync=sync.__module__):
                result = sync([lease], requested)
                device.refresh_from_db()
                self.assertEqual((device.ip, result["devices_skipped"]), ("192.168.1.30", 1))
