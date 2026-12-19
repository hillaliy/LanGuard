from django.conf import settings
from django.contrib.admin import AdminSite

# Navigation groups, in display order. Models missing here are listed under "Other".
NAVIGATION = (
    ("Inventory", ("core.Device", "core.DevicePort", "core.DeviceIPAddressAssignment")),
    ("Activity", (
        "core.NetworkEvent", "core.ScanRun", "core.DetailedPortScan", "core.NotificationDelivery",
    )),
    ("DNS", ("core.DeviceDNSActivity", "core.AdGuardUnmatchedClient")),
    ("Docker", ("core.DockerHost", "core.DockerContainer")),
    ("System", ("core.AppSettings", "core.SchedulerRuntimeState")),
    ("Users and access", ("auth.User", "auth.Group", "core.UserAccess", "authtoken.TokenProxy")),
)

# Django derives names such as "Device dns activitys" from these models.
NAVIGATION_NAMES = {
    "core.DeviceIPAddressAssignment": "IP address history",
    "core.NotificationDelivery": "Notification deliveries",
    "core.DeviceDNSActivity": "DNS activity",
    "core.AdGuardUnmatchedClient": "Unmatched DNS clients",
}


class LanGuardAdminSite(AdminSite):
    site_title = "LanGuard admin"
    site_header = "LanGuard"
    index_title = "Overview"

    def each_context(self, request):
        return {**super().each_context(request), "languard_version": settings.APP_VERSION}

    def get_app_list(self, request, app_label=None):
        apps = super().get_app_list(request, app_label)
        if app_label is not None:
            return apps

        models = {
            f"{app['app_label']}.{model['object_name']}": model
            for app in apps
            for model in app["models"]
        }
        for label, name in NAVIGATION_NAMES.items():
            if label in models:
                models[label]["name"] = name
        groups = [
            (name, [models.pop(label) for label in labels if label in models])
            for name, labels in NAVIGATION
        ]
        groups.append(("Other", list(models.values())))
        return [
            {
                "name": name,
                "app_label": name.lower().replace(" ", "-"),
                "app_url": "",
                "has_module_perms": True,
                "models": entries,
            }
            for name, entries in groups
            if entries
        ]

    def index(self, request, extra_context=None):
        from .admin_dashboard import dashboard_context

        return super().index(
            request,
            {"dashboard": dashboard_context(request.user), **(extra_context or {})},
        )
