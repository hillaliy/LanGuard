from django.contrib import admin
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html

from .admin_forms import AppSettingsForm
from .models import (
    AdGuardUnmatchedClient,
    AppSettings,
    Device,
    DeviceDNSActivity,
    DeviceIPAddressAssignment,
    DetailedPortScan,
    DevicePort,
    DeviceRelatedLink,
    DockerContainer,
    DockerHost,
    NetworkEvent,
    NotificationDelivery,
    SchedulerRuntimeState,
    ScanRun,
    UserAccess,
)

STATUS_TONES = {
    "online": "ok", "recently_seen": "info", "sleeping": "muted", "offline": "bad",
    "success": "ok", "sent": "ok", "running": "info", "healthy": "ok",
    "queued": "warn", "pending": "warn", "starting": "warn", "paused": "warn", "restarting": "warn",
    "failed": "bad", "unhealthy": "bad", "exited": "bad", "dead": "bad",
}


def pill(value, label=None, tone=None):
    if not value:
        return "-"
    return format_html(
        '<span class="lg-pill lg-{}">{}</span>',
        tone or STATUS_TONES.get(value, "muted"),
        label or value,
    )


class RecordedAdmin(admin.ModelAdmin):
    """Rows written by the scanner or an integration, so there is no "Add" form."""

    def has_add_permission(self, request, obj=None):
        return False


class SingletonAdmin(admin.ModelAdmin):
    """A single row: skip the list and open it directly."""

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not self.model.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        row = self.model.objects.first()
        if row is None or not self.has_view_or_change_permission(request):
            return super().changelist_view(request, extra_context)
        return HttpResponseRedirect(
            reverse(f"admin:core_{self.opts.model_name}_change", args=[row.pk])
        )


class DockerContainerInline(admin.TabularInline):
    model = DockerContainer
    extra = 0
    can_delete = False
    show_change_link = True
    fields = readonly_fields = (
        "name", "image", "state", "health", "network_mode", "linked_device", "last_seen",
    )

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(DockerHost)
class DockerHostAdmin(admin.ModelAdmin):
    list_display = ("name", "device", "enabled", "docker_version", "last_sync_at")
    list_filter = ("enabled", "architecture")
    search_fields = ("name", "device__name", "device__ip", "docker_name")
    autocomplete_fields = ("device",)
    inlines = [DockerContainerInline]


@admin.register(DockerContainer)
class DockerContainerAdmin(RecordedAdmin):
    list_display = ("name", "host", "image", "state_pill", "health_pill", "active", "last_seen")
    list_filter = ("active", "state", "health", "network_mode")
    search_fields = ("name", "container_id", "image", "host__name")
    autocomplete_fields = ("linked_device",)
    readonly_fields = ("first_seen", "last_seen")

    @admin.display(description="State", ordering="state")
    def state_pill(self, obj):
        return pill(obj.state, tone="ok" if obj.state == "running" else None)

    @admin.display(description="Health", ordering="health")
    def health_pill(self, obj):
        return pill(obj.health)


class DevicePortInline(admin.TabularInline):
    model = DevicePort
    extra = 0
    readonly_fields = ("firstseen", "lastseen")


class DeviceRelatedLinkInline(admin.TabularInline):
    model = DeviceRelatedLink
    extra = 0
    ordering = ("position", "id")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = (
        "name", "status_pill", "ip_address", "mac_address", "vendor",
        "classification", "lastseen",
    )
    list_filter = (
        "status", "online", "known", "is_visitor", "is_gateway", "archived",
        ("merged_into", admin.EmptyFieldListFilter),
        "status_source", "online_notification_preference", "offline_notification_preference", "vendor",
    )
    search_fields = ("name", "hostname", "ip", "mac", "vendor", "room")
    autocomplete_fields = ("merged_into", "merged_by")
    inlines = [DevicePortInline, DeviceRelatedLinkInline]
    fieldsets = (
        ("Identity", {"fields": (
            "name", ("ip", "mac"), ("hostname", "hostname_source"), ("vendor", "vendor_source"),
            ("role", "room"), ("icon", "secondary_icon"), "comments",
        )}),
        ("Classification", {"fields": (("known", "is_visitor"), ("is_gateway", "archived"))}),
        ("Presence", {"fields": (
            ("status", "online"), ("status_source", "status_reason"),
            ("firstseen", "lastseen"), ("last_status_check", "last_port_scan"), "missed_scans",
        )}),
        ("Alerts", {"fields": (
            ("online_notification_preference", "offline_notification_preference"),
            ("presence_expectation", "offline_attention_after_days"),
        )}),
        ("Links", {"fields": ("external_url", "external_url_follow_device_ip", "homebox_item_id")}),
        ("Merged interface", {
            "classes": ("collapse",),
            "fields": ("merged_into", "merged_by", "merged_at"),
        }),
        ("Collected data", {
            "classes": ("collapse",),
            "fields": (
                "identity_conflict_reason", "identity_conflict_detected_at",
                "attention_acknowledged_signature", "snmp_last_seen",
                "snmp_data", "asuswrt_data", "openwrt_data",
            ),
        }),
    )

    @admin.display(description="Status", ordering="status")
    def status_pill(self, obj):
        return pill(obj.status, obj.get_status_display())

    @admin.display(description="Type", ordering="known")
    def classification(self, obj):
        if obj.is_gateway:
            return pill("Gateway", tone="info")
        if obj.is_visitor:
            return pill("Visitor")
        return pill("Known", tone="ok") if obj.known else pill("Not known", tone="warn")

    @admin.display(description="IP", ordering="ip")
    def ip_address(self, obj):
        return format_html('<span class="lg-mono">{}</span>', obj.ip)

    @admin.display(description="MAC", ordering="mac")
    def mac_address(self, obj):
        return format_html('<span class="lg-mono">{}</span>', obj.mac)


@admin.register(DevicePort)
class DevicePortAdmin(admin.ModelAdmin):
    list_display = ("device", "protocol", "port", "service", "open", "lastseen")
    list_filter = ("open", "protocol", "service")
    search_fields = ("device__name", "device__ip", "port", "service")
    autocomplete_fields = ("device",)


@admin.register(DeviceIPAddressAssignment)
class DeviceIPAddressAssignmentAdmin(RecordedAdmin):
    list_display = ("device", "ip", "valid_from", "valid_until")
    list_filter = ("valid_from", "valid_until")
    search_fields = ("device__name", "device__mac", "ip")
    readonly_fields = ("device", "ip", "valid_from", "valid_until")


@admin.register(UserAccess)
class UserAccessAdmin(admin.ModelAdmin):
    list_display = ("user", "can_edit_devices", "can_edit_home_map", "can_run_scans")
    list_filter = ("can_edit_devices", "can_edit_home_map", "can_run_scans")
    search_fields = ("user__username", "user__first_name", "user__last_name")


@admin.register(DeviceDNSActivity)
class DeviceDNSActivityAdmin(RecordedAdmin):
    list_display = (
        "device", "domain", "provider", "query_type", "query_count", "blocked_count", "last_seen",
    )
    list_filter = ("provider", "query_type", "last_reason")
    search_fields = ("device__name", "device__ip", "domain")
    autocomplete_fields = ("device",)
    readonly_fields = ("first_seen", "last_seen")


@admin.register(AdGuardUnmatchedClient)
class AdGuardUnmatchedClientAdmin(RecordedAdmin):
    list_display = (
        "client", "provider", "query_count", "blocked_count", "last_domain", "last_seen",
    )
    list_filter = ("provider",)
    search_fields = ("client", "last_domain")
    readonly_fields = ("first_seen", "last_seen")


@admin.register(ScanRun)
class ScanRunAdmin(RecordedAdmin):
    list_display = (
        "started_at", "status_pill", "source", "networks",
        "devices_seen", "new_devices", "ports_opened", "ports_closed", "finished_at",
    )
    list_filter = ("status", "source", "started_at")
    date_hierarchy = "started_at"
    readonly_fields = ("started_at", "heartbeat_at", "finished_at")
    fieldsets = (
        ("Scan", {"fields": (
            ("status", "source"), "ip_range", "scan_ranges", "scan_range_labels",
            "started_at", "heartbeat_at", "finished_at",
        )}),
        ("Results", {"fields": (
            ("devices_seen", "new_devices", "online_devices"), ("ports_opened", "ports_closed"),
        )}),
        ("Failure", {"fields": (
            "error", ("failure_code", "failure_type"), ("failure_stage", "failure_fingerprint"),
        )}),
    )

    @admin.display(description="Status", ordering="status")
    def status_pill(self, obj):
        return pill(obj.status, obj.get_status_display())

    @admin.display(description="Networks", ordering="ip_range")
    def networks(self, obj):
        ranges = obj.scan_ranges if isinstance(obj.scan_ranges, list) and obj.scan_ranges else [obj.ip_range]
        return ", ".join(str(value) for value in ranges)


@admin.register(SchedulerRuntimeState)
class SchedulerRuntimeStateAdmin(SingletonAdmin):
    list_display = ("heartbeat_at", "next_scan_at", "stopped_at", "updated_at")
    readonly_fields = (
        "singleton_key",
        "heartbeat_at",
        "next_scan_at",
        "stopped_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False


@admin.register(DetailedPortScan)
class DetailedPortScanAdmin(RecordedAdmin):
    list_display = (
        "device", "status_pill", "scanned_ports", "total_ports",
        "requested_by", "created_at", "finished_at",
    )
    list_filter = ("status",)
    search_fields = ("device__name", "device__ip", "device__mac", "requested_by__username")
    autocomplete_fields = ("device", "requested_by")
    readonly_fields = ("created_at", "started_at", "finished_at")

    @admin.display(description="Status", ordering="status")
    def status_pill(self, obj):
        return pill(obj.status, obj.get_status_display())


@admin.register(NetworkEvent)
class NetworkEventAdmin(RecordedAdmin):
    list_display = ("message", "event_type", "device", "notified", "created_at")
    list_filter = ("event_type", "notified", "created_at")
    date_hierarchy = "created_at"
    search_fields = ("message", "device__name", "device__ip", "device__mac")
    raw_id_fields = ("scan_run", "device", "device_port")
    readonly_fields = ("created_at",)


@admin.register(NotificationDelivery)
class NotificationDeliveryAdmin(RecordedAdmin):
    list_display = ("channel", "status_pill", "event", "attempts", "created_at", "sent_at")
    list_filter = ("channel", "status", "created_at")
    search_fields = ("event__message", "error")
    raw_id_fields = ("event",)
    readonly_fields = ("created_at", "sent_at")

    @admin.display(description="Status", ordering="status")
    def status_pill(self, obj):
        return pill(obj.status, obj.get_status_display())


def _integration(title, *fields):
    return (title, {"classes": ("collapse",), "fields": fields})


@admin.register(AppSettings)
class AppSettingsAdmin(SingletonAdmin):
    form = AppSettingsForm
    list_display = ("__str__", "ip_range", "scan_interval", "time_zone", "updated_at")
    readonly_fields = ("singleton_key", "updated_at")
    fieldsets = (
        ("Scanning", {"fields": ("ip_range", "scan_ranges", "scan_range_labels", "scan_interval")}),
        ("General", {"fields": (
            "time_zone", "version_check_interval", "last_notified_version",
            "activity_cleanup_retention_days", "home_map_layout", "singleton_key", "updated_at",
        )}),
        ("Notification rules", {"fields": (
            "notifications_enabled",
            ("notify_new_devices", "notify_port_changes"),
            ("notify_device_online", "notify_device_offline"),
            ("notify_version_updates", "notify_speedtest_changes"),
            "notification_quiet_hours_enabled",
            ("notification_quiet_hours_start", "notification_quiet_hours_end"),
            "notification_quiet_hours_days",
        )}),
        _integration("Discord", "discord_enabled", "discord_webhook"),
        _integration("Telegram", "telegram_enabled", "telegram_api_url", "telegram_token", "telegram_user_id"),
        _integration("ntfy", "ntfy_enabled", "ntfy_server_url", "ntfy_topic", "ntfy_priority"),
        _integration("Webhook", "webhook_enabled", "webhook_url", "webhook_secret"),
        _integration("SNMP", "snmp_enabled", "snmp_community"),
        _integration(
            "AdGuard Home", "adguard_enabled", "adguard_url", "adguard_username", "adguard_password",
            "adguard_sync_interval", "adguard_retention_days", "adguard_last_sync_at", "adguard_last_error",
        ),
        _integration(
            "Pi-hole", "pihole_enabled", "pihole_url", "pihole_password",
            "pihole_sync_interval", "pihole_retention_days",
            "pihole_dhcp_enabled", "pihole_dhcp_create_devices",
            "pihole_last_sync_at", "pihole_last_query_id", "pihole_last_error",
        ),
        _integration(
            "Technitium", "technitium_enabled", "technitium_url", "technitium_api_token",
            "technitium_sync_interval", "technitium_retention_days",
            "technitium_dhcp_enabled", "technitium_dhcp_create_devices",
            "technitium_last_sync_at", "technitium_last_query_at", "technitium_last_query_row",
            "technitium_last_sync_summary", "technitium_last_error",
        ),
        _integration(
            "DHCP leases", "dhcp_enabled", "dhcp_format", "dhcp_lease_file", "dhcp_create_devices",
            "dhcp_sync_interval", "dhcp_last_sync_at", "dhcp_last_sync_summary", "dhcp_last_error",
        ),
        _integration(
            "ASUSWRT", "asuswrt_enabled", "asuswrt_url", "asuswrt_username", "asuswrt_password",
            "asuswrt_verify_ssl", "asuswrt_create_devices", "asuswrt_sync_interval",
            "asuswrt_last_sync_at", "asuswrt_last_sync_summary", "asuswrt_last_error", "asuswrt_auth_failed",
        ),
        _integration(
            "OpenWrt", "openwrt_enabled", "openwrt_url", "openwrt_username", "openwrt_password",
            "openwrt_verify_ssl", "openwrt_create_devices", "openwrt_sync_interval",
            "openwrt_last_sync_at", "openwrt_last_sync_summary", "openwrt_last_error", "openwrt_auth_failed",
        ),
        _integration("HomeBox", "homebox_enabled", "homebox_url", "homebox_api_token"),
        _integration(
            "Speedtest Tracker", "speedtest_tracker_enabled", "speedtest_tracker_url",
            "speedtest_tracker_api_token", "speedtest_last_result_id", "speedtest_last_healthy",
        ),
    )
