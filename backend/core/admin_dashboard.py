"""Read-only figures for the admin overview. Nothing here may write to the database."""

from datetime import timedelta
from urllib.parse import urlencode

from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone

from .models import (
    AppSettings,
    ControllerConnection,
    Device,
    MqttSettings,
    NetworkEvent,
    NotificationDelivery,
    ScanRun,
)
from .scheduler_runtime import scheduler_runtime_payload

RECENT_EVENTS = 8
SETTINGS_INTEGRATIONS = (
    ("AdGuard Home", "adguard"),
    ("Pi-hole", "pihole"),
    ("Technitium", "technitium"),
    ("DHCP leases", "dhcp"),
    ("ASUSWRT", "asuswrt"),
    ("OpenWrt", "openwrt"),
)


def _changelist(model, **filters):
    url = reverse(f"admin:core_{model}_changelist")
    return f"{url}?{urlencode(filters)}" if filters else url


def _device_cards():
    inventory = {"archived__exact": 0, "merged_into__isempty": 1}
    counts = Device.objects.filter(archived=False, merged_into__isnull=True).aggregate(
        total=Count("pk"),
        online=Count("pk", filter=Q(online=True)),
        unknown=Count("pk", filter=Q(known=False)),
    )
    return [
        {"label": "Devices", "value": counts["total"], "tone": "info",
         "url": _changelist("device", **inventory)},
        {"label": "Online", "value": counts["online"], "tone": "ok",
         "url": _changelist("device", **inventory, online__exact=1)},
        {"label": "Not marked Known", "value": counts["unknown"],
         "tone": "warn" if counts["unknown"] else "muted",
         "url": _changelist("device", **inventory, known__exact=0)},
    ]


def _failed_notifications_card(now):
    since = now - timedelta(days=1)
    failed = NotificationDelivery.objects.filter(
        status=NotificationDelivery.Status.FAILED, created_at__gte=since,
    ).count()
    return {
        "label": "Failed notifications, 24 h",
        "value": failed,
        "tone": "bad" if failed else "muted",
        "url": _changelist("notificationdelivery", status__exact="failed",
                           created_at__gte=since.strftime("%Y-%m-%d %H:%M:%S")),
    }


def _integration(name, last_error, last_success):
    if last_error:
        state, tone = "Error", "bad"
    elif last_success:
        state, tone = "Working", "ok"
    else:
        state, tone = "Waiting", "warn"
    return {"name": name, "state": state, "tone": tone, "last_success": last_success}


def _integrations():
    rows = []
    config = AppSettings.objects.first()
    if config:
        rows += [
            _integration(name, getattr(config, f"{key}_last_error"), getattr(config, f"{key}_last_sync_at"))
            for name, key in SETTINGS_INTEGRATIONS
            if getattr(config, f"{key}_enabled")
        ]
    rows += [
        _integration(connection.get_provider_display(), connection.last_error, connection.last_sync_at)
        for connection in ControllerConnection.objects.filter(enabled=True).order_by("provider")
    ]
    rows += [
        _integration("MQTT", mqtt.last_error, mqtt.last_publish_at)
        for mqtt in MqttSettings.objects.filter(enabled=True)
    ]
    return rows


def dashboard_context(user):
    """Only include what this user may already open in the admin."""
    now = timezone.now()

    def can_view(model):
        return user.has_perm(f"core.view_{model}") or user.has_perm(f"core.change_{model}")

    context = {"cards": []}
    if can_view("device"):
        context["cards"] += _device_cards()
    if can_view("notificationdelivery"):
        context["cards"].append(_failed_notifications_card(now))
    if can_view("scanrun"):
        context["show_scan"] = True
        context["last_scan"] = ScanRun.objects.first()
    if can_view("schedulerruntimestate"):
        context["scheduler"] = scheduler_runtime_payload(now=now)
    if can_view("networkevent"):
        context["show_events"] = True
        context["events"] = NetworkEvent.objects.all()[:RECENT_EVENTS]
    if can_view("appsettings"):
        context["show_integrations"] = True
        context["integrations"] = _integrations()
    return context
