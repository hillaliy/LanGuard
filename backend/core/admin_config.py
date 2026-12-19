from django.contrib.admin.apps import AdminConfig


class LanGuardAdminConfig(AdminConfig):
    """Kept apart from core.apps so Django still finds a single default config there."""

    default_site = "core.admin_site.LanGuardAdminSite"
