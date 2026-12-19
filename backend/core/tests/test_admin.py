from django.contrib import admin
from django.contrib.auth.models import Permission, User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from core.admin_forms import APP_SETTINGS_SECRETS
from core.models import (
    AppSettings,
    Device,
    NetworkEvent,
    NotificationDelivery,
    ScanRun,
    SchedulerRuntimeState,
)

PLAIN_STATIC = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(STORAGES=PLAIN_STATIC)
class AdminTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("admin", password="correct-horse-battery")
        self.client.force_login(self.user)

    def device(self, **values):
        defaults = {"name": "Printer", "ip": "192.168.1.20", "mac": "AA:BB:CC:00:00:01"}
        return Device.objects.create(**{**defaults, **values})

    def test_login_page_is_branded(self):
        self.client.logout()
        response = self.client.get(reverse("admin:login"))
        self.assertContains(response, "core/admin/languard.css")
        self.assertNotContains(response, "lg-version")

    def test_every_registered_list_and_add_page_renders(self):
        device = self.device()
        event = NetworkEvent.objects.create(device=device, event_type="new_device", message="Found")
        NotificationDelivery.objects.create(event=event, channel="ntfy", status="failed")
        ScanRun.objects.create(ip_range="192.168.1.0/24", status="success")
        for model in admin.site._registry:
            name = f"admin:{model._meta.app_label}_{model._meta.model_name}"
            with self.subTest(model=name):
                self.assertEqual(self.client.get(reverse(f"{name}_changelist")).status_code, 200)
                self.assertIn(self.client.get(reverse(f"{name}_add")).status_code, (200, 403))
                row = model._default_manager.first()
                if row:
                    url = reverse(f"{name}_change", args=[row.pk])
                    self.assertEqual(self.client.get(url).status_code, 200)

    def test_navigation_lists_every_registered_model_once(self):
        request = RequestFactory().get("/admin/")
        request.user = self.user
        groups = admin.site.get_app_list(request)
        names = [model["object_name"] for group in groups for model in group["models"]]
        self.assertCountEqual(names, [model._meta.object_name for model in admin.site._registry])
        self.assertNotIn("Other", [group["name"] for group in groups])

    def test_forms_show_every_editable_field(self):
        """A field missing from the fieldsets would silently disappear from the admin."""
        request = RequestFactory().get("/admin/")
        request.user = self.user
        for model in (Device, AppSettings, ScanRun):
            model_admin = admin.site._registry[model]
            shown = admin.utils.flatten_fieldsets(model_admin.get_fieldsets(request))
            editable = [field.name for field in model._meta.fields if field.editable and not field.primary_key]
            with self.subTest(model=model.__name__):
                self.assertEqual(set(editable) - set(shown), set())
                self.assertEqual(len(shown), len(set(shown)))

    def test_overview_counts_and_links(self):
        self.device(known=True)
        self.device(mac="AA:BB:CC:00:00:02", online=False)
        self.device(mac="AA:BB:CC:00:00:03", archived=True)
        NotificationDelivery.objects.create(channel="ntfy", status="failed")
        response = self.client.get(reverse("admin:index"))
        cards = response.context["dashboard"]["cards"]
        self.assertEqual([card["value"] for card in cards], [2, 1, 1, 1])
        for card in cards:
            with self.subTest(card=card["label"]):
                page = self.client.get(card["url"])
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.context["cl"].result_count, card["value"])

    def test_overview_reads_without_creating_settings(self):
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)
        self.assertFalse(AppSettings.objects.exists())
        self.assertFalse(SchedulerRuntimeState.objects.exists())

    def test_overview_hides_data_the_user_may_not_view(self):
        NetworkEvent.objects.create(event_type="new_device", message="Private event")
        limited = User.objects.create_user("helper", password="correct-horse-battery", is_staff=True)
        self.client.force_login(limited)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.context["dashboard"], {"cards": []})
        self.assertNotContains(response, "Private event")

        limited.user_permissions.add(Permission.objects.get(codename="view_networkevent"))
        self.assertContains(self.client.get(reverse("admin:index")), "Private event")

    def test_settings_open_directly_and_cannot_be_deleted(self):
        config = AppSettings.load()
        url = reverse("admin:core_appsettings_change", args=[config.pk])
        self.assertRedirects(self.client.get(reverse("admin:core_appsettings_changelist")), url)
        self.assertEqual(
            self.client.post(reverse("admin:core_appsettings_delete", args=[config.pk])).status_code, 403,
        )

    def test_saved_secrets_are_never_rendered(self):
        config = AppSettings.load()
        for name in APP_SETTINGS_SECRETS:
            setattr(config, name, f"https://hidden.example/{name}")
        config.save()
        response = self.client.get(reverse("admin:core_appsettings_change", args=[config.pk]))
        self.assertNotContains(response, "hidden.example")
        self.assertContains(response, "A value is saved.", count=len(APP_SETTINGS_SECRETS))

    def test_every_write_only_api_setting_is_a_secret(self):
        from core.serializers.settings import AppSettingsSerializer

        write_only = {
            name for name, field in AppSettingsSerializer().fields.items()
            if field.write_only and not name.startswith("clear_")
        }
        self.assertEqual(write_only, set(APP_SETTINGS_SECRETS))

    def settings_form(self, config, **changes):
        model_admin = admin.site._registry[AppSettings]
        request = RequestFactory().get("/admin/")
        request.user = self.user
        form_class = model_admin.get_form(request, config, change=True)
        form = form_class(instance=config)
        data = {}
        for name in form.fields:
            if name in APP_SETTINGS_SECRETS:
                continue
            value = form[name].value()
            if value is not None and value is not False:
                data[name] = value
                if form.fields[name].show_hidden_initial:
                    data[f"initial-{name}"] = value
        return form_class({**data, **changes}, instance=config)

    def test_secret_is_kept_replaced_or_removed(self):
        config = AppSettings.load()
        config.pihole_password = "old-secret"
        config.discord_webhook = "https://hidden.example/hook"
        config.save()

        form = self.settings_form(config, scan_interval="25")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.changed_data, ["scan_interval"])
        form.save()
        config.refresh_from_db()
        self.assertEqual(config.pihole_password, "old-secret")
        self.assertEqual(config.discord_webhook, "https://hidden.example/hook")

        form = self.settings_form(config, pihole_password="new-secret")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.changed_data, ["pihole_password"])
        form.save()
        config.refresh_from_db()
        self.assertEqual(config.pihole_password, "new-secret")

        form = self.settings_form(config, **{"pihole_password-clear": "on"})
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        config.refresh_from_db()
        self.assertEqual(config.pihole_password, "")

    def test_invalid_secret_is_not_echoed(self):
        form = self.settings_form(AppSettings.load(), discord_webhook="not-a-url")
        self.assertFalse(form.is_valid())
        self.assertNotIn("not-a-url", str(form["discord_webhook"]))
