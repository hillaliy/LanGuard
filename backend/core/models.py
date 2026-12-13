import ipaddress
from urllib.parse import urlsplit, urlunsplit

from django.db import models, transaction
from django.conf import settings
from django.utils import timezone


QUIET_HOURS_DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class NetworkLink(models.Model):
    class Kind(models.TextChoices):
        ETHERNET = "ethernet", "Ethernet"
        WIFI = "wifi", "Wi-Fi"
        UNKNOWN = "unknown", "Unknown"

    source = models.ForeignKey("Device", on_delete=models.CASCADE, related_name="outgoing_network_links")
    target = models.ForeignKey("Device", on_delete=models.CASCADE, related_name="incoming_network_links")
    source_port = models.CharField(max_length=128, blank=True, default="")
    target_port = models.CharField(max_length=128, blank=True, default="")
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.UNKNOWN)
    label = models.CharField(max_length=100, blank=True, default="")
    origin = models.CharField(max_length=16, choices=[("manual", "Manual"), ("lldp", "LLDP")], default="manual")
    evidence_key = models.CharField(max_length=64, blank=True, default="")
    observed_at = models.DateTimeField(blank=True, null=True)
    signature = models.CharField(max_length=64, unique=True, editable=False)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["pk"]
        constraints = [models.CheckConstraint(condition=~models.Q(source=models.F("target")), name="network_link_distinct_interfaces")]


class NetworkMapLayout(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    positions = models.JSONField(default=dict, blank=True)
    revision = models.PositiveIntegerField(default=0)


class NetworkMapPreference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="network_map_preference")
    show_lldp_suggestions = models.BooleanField(default=False)


class NetworkInternetConnection(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    enabled = models.BooleanField(default=False)
    target = models.ForeignKey('Device', null=True, blank=True, on_delete=models.SET_NULL, related_name='internet_uplinks')
    kind = models.CharField(max_length=16, default='unknown', choices=[
        ('ethernet', 'Ethernet'), ('wifi', 'Wi-Fi'), ('unknown', 'Unknown'),
    ])
    revision = models.PositiveIntegerField(default=0)


class NetworkLinkDismissal(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)


def default_quiet_hours_days():
    return list(QUIET_HOURS_DAY_KEYS)


def default_scan_ranges():
    return ["192.168.1.0/24"]


def default_scan_range_labels():
    return {"192.168.1.0/24": "Primary network"}


def default_scan_range_label(index):
    return "Primary network" if index == 0 else f"Network {index + 1}"


class Device(models.Model):
    class NotificationPreference(models.TextChoices):
        INHERIT = "inherit", "Use global setting"
        ALWAYS = "always", "Always notify"
        NEVER = "never", "Never notify"

    class PresenceExpectation(models.TextChoices):
        AUTOMATIC = "automatic", "Automatic"
        ALWAYS = "always", "Always expected"
        OCCASIONAL = "occasional", "Occasionally present"
        NEVER = "never", "Do not monitor absence"

    class IdentitySource(models.TextChoices):
        REVERSE_DNS = "reverse_dns", "Reverse DNS"
        MDNS = "mdns", "mDNS"
        LLMNR = "llmnr", "LLMNR"
        NETBIOS = "netbios", "NetBIOS"
        SSDP = "ssdp", "SSDP / UPnP"
        SNMP = "snmp", "SNMP"
        HTTP = "http", "Device web interface"
        ARP = "arp", "ARP"
        MANUF = "manuf", "Wireshark manuf"
        INFERRED = "inferred", "Inferred"
        IMPORTED = "imported", "Imported inventory"
        PIHOLE = "pihole", "Pi-hole DHCP"
        TECHNITIUM = "technitium", "Technitium DHCP"
        DHCP = "dhcp", "DHCP lease source"
        ASUSWRT = "asuswrt", "ASUSWRT router"
        OPENWRT = "openwrt", "OpenWrt router"
        UNIFI = "unifi", "UniFi Network"
        OMADA = "omada", "Omada controller"
        ROUTEROS = "routeros", "RouterOS router"
        OPNSENSE = "opnsense", "OPNsense firewall"
        PFSENSE = "pfsense", "pfSense firewall"

    class Status(models.TextChoices):
        ONLINE = "online", "Online"
        RECENTLY_SEEN = "recently_seen", "Recently seen"
        SLEEPING = "sleeping", "Sleeping"
        OFFLINE = "offline", "Offline"

    class StatusSource(models.TextChoices):
        ARP = "arp", "ARP"
        LOCAL = "local", "Local scanner"
        PORT = "port", "Port"
        ICMP = "icmp", "ICMP"
        UNIFI = "unifi", "UniFi"
        OMADA = "omada", "Omada"
        ROUTEROS = "routeros", "RouterOS"
        OPNSENSE = "opnsense", "OPNsense"
        PFSENSE = "pfsense", "pfSense"
        RECENT = "recent", "Recent"
        NONE = "none", "None"

    icon = models.CharField(max_length=255, default="plus")
    secondary_icon = models.CharField(max_length=255, blank=True, default="")
    name = models.CharField(max_length=100, default="Device")
    hostname = models.CharField(max_length=255, blank=True, default="")
    hostname_source = models.CharField(
        max_length=32,
        choices=IdentitySource.choices,
        blank=True,
        default="",
    )
    ip = models.GenericIPAddressField()
    mac = models.CharField(max_length=17, unique=True)
    vendor = models.CharField(max_length=255, blank=True, default="")
    vendor_source = models.CharField(
        max_length=32,
        choices=IdentitySource.choices,
        blank=True,
        default="",
    )
    comments = models.TextField(blank=True, default="")
    external_url = models.URLField(max_length=2048, blank=True, default="")
    external_url_follow_device_ip = models.BooleanField(default=False)
    homebox_item_id = models.UUIDField(null=True, blank=True)
    archived = models.BooleanField(default=False, db_index=True)
    online_notification_preference = models.CharField(
        max_length=16,
        choices=NotificationPreference.choices,
        default=NotificationPreference.INHERIT,
    )
    offline_notification_preference = models.CharField(
        max_length=16,
        choices=NotificationPreference.choices,
        default=NotificationPreference.INHERIT,
    )
    presence_expectation = models.CharField(
        max_length=16,
        choices=PresenceExpectation.choices,
        default=PresenceExpectation.AUTOMATIC,
    )
    offline_attention_after_days = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
    )
    attention_acknowledged_signature = models.CharField(max_length=64, blank=True, default="")
    identity_conflict_reason = models.CharField(max_length=255, blank=True, default="")
    identity_conflict_detected_at = models.DateTimeField(blank=True, null=True)
    role = models.CharField(max_length=32, blank=True, default="device")
    room = models.CharField(max_length=100, blank=True, default="")
    online = models.BooleanField(default=True)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.ONLINE,
    )
    status_source = models.CharField(
        max_length=32,
        choices=StatusSource.choices,
        default=StatusSource.ARP,
    )
    status_reason = models.CharField(max_length=255, blank=True, default="")
    firstseen = models.DateTimeField(default=timezone.now)
    lastseen = models.DateTimeField(default=timezone.now)
    last_status_check = models.DateTimeField(blank=True, null=True)
    last_port_scan = models.DateTimeField(blank=True, null=True)
    snmp_data = models.JSONField(default=dict, blank=True)
    asuswrt_data = models.JSONField(default=dict, blank=True)
    openwrt_data = models.JSONField(default=dict, blank=True)
    snmp_last_seen = models.DateTimeField(blank=True, null=True)
    missed_scans = models.PositiveIntegerField(default=0)
    known = models.BooleanField(default=False)
    is_visitor = models.BooleanField(default=False, db_index=True)
    is_gateway = models.BooleanField(default=False)
    merged_into = models.ForeignKey(
        "self",
        related_name="merged_interfaces",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
    )
    merged_at = models.DateTimeField(blank=True, null=True)
    merged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="device_interface_merges",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )

    class Meta:
        ordering = ["-online", "name", "ip"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(is_visitor=False) | models.Q(known=True),
                name="visitor_device_must_be_known",
            ),
            models.CheckConstraint(
                condition=~models.Q(merged_into=models.F("id")),
                name="device_cannot_merge_into_itself",
            ),
        ]

    def __str__(self):
        return f"Device: {self.name} - IP:{self.ip}"

    @property
    def primary_device(self):
        return self.merged_into or self

    @property
    def is_merged_interface(self):
        return self.merged_into_id is not None

    def save(self, *args, **kwargs):
        ip_observed_at = kwargs.pop("ip_observed_at", None) or timezone.now()
        close_competing_ip_assignments = kwargs.pop(
            "close_competing_ip_assignments",
            True,
        )
        update_fields = kwargs.get("update_fields")
        track_ip = self._state.adding or update_fields is None or "ip" in update_fields
        if not track_ip:
            return super().save(*args, **kwargs)

        was_adding = self._state.adding
        with transaction.atomic():
            if not was_adding and self.pk:
                type(self).objects.select_for_update().only("pk").get(pk=self.pk)
            result = super().save(*args, **kwargs)
            record_device_ip_assignment(
                self,
                observed_at=ip_observed_at,
                close_competing=close_competing_ip_assignments,
            )
            return result

    @property
    def effective_external_url(self):
        if not self.external_url or not self.external_url_follow_device_ip:
            return self.external_url

        try:
            current_ip = ipaddress.ip_address(self.ip)
            parsed = urlsplit(self.external_url)
            if current_ip.version != 4 or not parsed.hostname:
                return self.external_url
            port = f":{parsed.port}" if parsed.port is not None else ""
            return urlunsplit(
                (parsed.scheme, f"{current_ip}{port}", parsed.path, parsed.query, parsed.fragment)
            )
        except (TypeError, ValueError):
            return self.external_url


class ControllerConnection(models.Model):
    class Provider(models.TextChoices):
        UNIFI = "unifi", "UniFi Network"
        OMADA = "omada", "TP-Link Omada"
        ROUTEROS = "routeros", "MikroTik RouterOS"
        OPNSENSE = "opnsense", "OPNsense"
        PFSENSE = "pfsense", "pfSense"

    provider = models.CharField(max_length=32, choices=Provider.choices, unique=True)
    enabled = models.BooleanField(default=False)
    url = models.URLField(max_length=2048, blank=True)
    api_key = models.CharField(max_length=512, blank=True)
    site_id = models.CharField(max_length=128, null=True, blank=True)
    controller_id = models.CharField(max_length=128, blank=True, default="")
    client_id = models.CharField(max_length=128, blank=True, default="")
    username = models.CharField(max_length=128, blank=True, default="")
    verify_ssl = models.BooleanField(default=True)
    sync_interval = models.PositiveIntegerField(default=5)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_result = models.JSONField(default=dict, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
    lock_until = models.DateTimeField(null=True, blank=True)


class ControllerDeviceLink(models.Model):
    connection = models.ForeignKey(ControllerConnection, on_delete=models.CASCADE)
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="controller_links")
    external_id = models.CharField(max_length=128)
    metadata = models.JSONField(default=dict)
    observed_at = models.DateTimeField()
    synced_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("connection", "device"), name="unique_controller_device"),
        ]


class DeviceRelatedLink(models.Model):
    device = models.ForeignKey(
        Device,
        related_name="related_links",
        on_delete=models.CASCADE,
    )
    label = models.CharField(max_length=100)
    url = models.URLField(max_length=2048)
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["device", "url"],
                name="unique_device_related_link_url",
            )
        ]

    def __str__(self):
        return f"{self.device.name}: {self.label}"


class DeviceIPAddressAssignment(models.Model):
    device = models.ForeignKey(
        Device,
        related_name="ip_assignments",
        on_delete=models.CASCADE,
    )
    ip = models.GenericIPAddressField(db_index=True)
    valid_from = models.DateTimeField(db_index=True)
    valid_until = models.DateTimeField(blank=True, null=True, db_index=True)

    class Meta:
        ordering = ["-valid_from", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["device"],
                condition=models.Q(valid_until__isnull=True),
                name="unique_active_device_ip_assignment",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(valid_until__isnull=True)
                    | models.Q(valid_until__gte=models.F("valid_from"))
                ),
                name="device_ip_assignment_valid_range",
            ),
        ]
        indexes = [
            models.Index(
                fields=["ip", "valid_from", "valid_until"],
                name="core_ip_assignment_lookup_idx",
            ),
        ]

    def __str__(self):
        end = self.valid_until.isoformat() if self.valid_until else "present"
        return f"{self.device.name}: {self.ip} ({self.valid_from.isoformat()} - {end})"


def record_device_ip_assignment(device, *, observed_at, close_competing=True):
    observed_at = observed_at or timezone.now()
    active_assignments = list(
        DeviceIPAddressAssignment.objects.select_for_update().filter(
            device=device,
            valid_until__isnull=True,
        )
    )
    current_assignment = next(
        (
            assignment
            for assignment in active_assignments
            if assignment.ip == device.ip
        ),
        None,
    )
    if current_assignment is None:
        for assignment in active_assignments:
            assignment.valid_until = max(observed_at, assignment.valid_from)
            assignment.save(update_fields=["valid_until"])

        current_assignment = DeviceIPAddressAssignment.objects.create(
            device=device,
            ip=device.ip,
            valid_from=observed_at,
        )

    if close_competing:
        competing_assignments = list(
            DeviceIPAddressAssignment.objects.select_for_update()
            .filter(ip=device.ip, valid_until__isnull=True)
            .exclude(device=device)
        )
        for assignment in competing_assignments:
            assignment.valid_until = max(observed_at, assignment.valid_from)
            assignment.save(update_fields=["valid_until"])

    return current_assignment


class DevicePort(models.Model):
    device = models.ForeignKey(Device, related_name="ports", on_delete=models.CASCADE)
    port = models.PositiveIntegerField()
    protocol = models.CharField(max_length=8, default="tcp")
    service = models.CharField(max_length=64, blank=True, default="")
    open = models.BooleanField(default=True)
    firstseen = models.DateTimeField(default=timezone.now)
    lastseen = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["port"]
        constraints = [
            models.UniqueConstraint(
                fields=["device", "port", "protocol"],
                name="unique_device_port_protocol",
            )
        ]

    def __str__(self):
        status = "open" if self.open else "closed"
        return f"{self.device.name} {self.protocol}/{self.port} {status}"


class DockerHost(models.Model):
    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    device = models.OneToOneField(
        Device,
        related_name="docker_host",
        on_delete=models.CASCADE,
    )
    name = models.CharField(max_length=100)
    enabled = models.BooleanField(default=True)
    sync_interval = models.PositiveIntegerField(default=5)
    sync_requested = models.BooleanField(default=True)
    docker_name = models.CharField(max_length=255, blank=True, default="")
    docker_version = models.CharField(max_length=64, blank=True, default="")
    operating_system = models.CharField(max_length=255, blank=True, default="")
    architecture = models.CharField(max_length=64, blank=True, default="")
    last_sync_at = models.DateTimeField(blank=True, null=True)
    last_error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]

    def __str__(self):
        return self.name


class DockerContainer(models.Model):
    host = models.ForeignKey(
        DockerHost,
        related_name="containers",
        on_delete=models.CASCADE,
    )
    linked_device = models.ForeignKey(
        Device,
        related_name="docker_containers",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )
    container_id = models.CharField(max_length=64)
    name = models.CharField(max_length=255)
    image = models.CharField(max_length=512, blank=True, default="")
    image_id = models.CharField(max_length=255, blank=True, default="")
    state = models.CharField(max_length=32, blank=True, default="")
    health = models.CharField(max_length=32, blank=True, default="")
    status = models.CharField(max_length=255, blank=True, default="")
    network_mode = models.CharField(max_length=64, blank=True, default="")
    addresses = models.JSONField(default=list, blank=True)
    published_ports = models.JSONField(default=list, blank=True)
    started_at = models.DateTimeField(blank=True, null=True)
    restart_count = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name", "container_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["host", "container_id"],
                name="unique_docker_container_per_host",
            )
        ]
        indexes = [
            models.Index(fields=["host", "active"], name="core_docker_host_active_idx"),
            models.Index(fields=["linked_device", "active"], name="core_docker_device_active_idx"),
        ]

    def __str__(self):
        return f"{self.host.name}: {self.name}"


class DeviceDNSActivity(models.Model):
    provider = models.CharField(max_length=16, default="adguard", db_index=True)
    device = models.ForeignKey(
        Device,
        related_name="dns_activity",
        on_delete=models.CASCADE,
    )
    domain = models.CharField(max_length=253)
    query_type = models.CharField(max_length=16, blank=True, default="")
    query_count = models.PositiveBigIntegerField(default=0)
    blocked_count = models.PositiveBigIntegerField(default=0)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    last_status = models.CharField(max_length=32, blank=True, default="")
    last_reason = models.CharField(max_length=64, blank=True, default="")
    last_service_name = models.CharField(max_length=128, blank=True, default="")

    class Meta:
        ordering = ["-last_seen", "domain", "query_type"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "device", "domain", "query_type"],
                name="unique_device_dns_domain_type",
            )
        ]
        indexes = [
            models.Index(
                fields=["device", "-last_seen"],
                name="core_dns_device_seen_idx",
            ),
            models.Index(
                fields=["device", "-blocked_count"],
                name="core_dns_device_blocked_idx",
            ),
        ]

    def __str__(self):
        return f"{self.device.name} - {self.domain} ({self.query_type or 'DNS'})"


class AdGuardUnmatchedClient(models.Model):
    provider = models.CharField(max_length=16, default="adguard", db_index=True)
    client = models.CharField(max_length=255)
    query_count = models.PositiveBigIntegerField(default=0)
    blocked_count = models.PositiveBigIntegerField(default=0)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    last_domain = models.CharField(max_length=253, blank=True, default="")
    last_status = models.CharField(max_length=32, blank=True, default="")
    last_reason = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["-last_seen", "client"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "client"],
                name="unique_dns_provider_unmatched_client",
            )
        ]
        indexes = [
            models.Index(fields=["-last_seen"], name="core_ag_unmatched_seen_idx"),
            models.Index(fields=["-query_count"], name="core_ag_unmatched_query_idx"),
        ]

    def __str__(self):
        return self.client


class ScanRun(models.Model):
    class Source(models.TextChoices):
        MANUAL = "manual", "Manual"
        SCHEDULED = "scheduled", "Scheduled"
        COMMAND = "command", "Command"

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"

    ip_range = models.CharField(max_length=64)
    scan_ranges = models.JSONField(default=list, blank=True)
    scan_range_labels = models.JSONField(default=dict, blank=True)
    source = models.CharField(
        max_length=16,
        choices=Source.choices,
        default=Source.COMMAND,
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.RUNNING,
    )
    started_at = models.DateTimeField(default=timezone.now)
    heartbeat_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(blank=True, null=True)
    devices_seen = models.PositiveIntegerField(default=0)
    new_devices = models.PositiveIntegerField(default=0)
    online_devices = models.PositiveIntegerField(default=0)
    ports_opened = models.PositiveIntegerField(default=0)
    ports_closed = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True, default="")
    failure_code = models.CharField(max_length=32, blank=True, default="")
    failure_type = models.CharField(max_length=64, blank=True, default="")
    failure_stage = models.CharField(max_length=32, blank=True, default="")
    failure_fingerprint = models.CharField(max_length=16, blank=True, default="")

    class Meta:
        ordering = ["-started_at"]
        indexes = [
            models.Index(fields=["-started_at"], name="core_scanrun_started_desc_idx"),
            models.Index(fields=["status", "-started_at"], name="core_scanrun_status_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["status"],
                condition=models.Q(status="running"),
                name="one_active_network_scan",
            ),
        ]

    def __str__(self):
        return f"Scan {self.ip_range} - {self.status}"


class SchedulerRuntimeState(models.Model):
    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    heartbeat_at = models.DateTimeField(blank=True, null=True)
    next_scan_at = models.DateTimeField(blank=True, null=True)
    stopped_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Scheduler runtime state"
        verbose_name_plural = "Scheduler runtime state"

    def __str__(self):
        return "Scheduler runtime state"


class NetworkMapCommand(models.Model):
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    path = models.CharField(max_length=160)
    method = models.CharField(max_length=6)
    body = models.JSONField(default=dict)
    status = models.CharField(max_length=12, default="queued", choices=[
        ("queued", "Queued"), ("succeeded", "Succeeded"), ("failed", "Failed"),
    ])
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        constraints = [models.UniqueConstraint(fields=["requested_by", "request_id"], name="unique_map_command_request")]
        indexes = [models.Index(fields=["status", "id"], name="map_command_queue_idx")]


class DetailedPortScan(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    device = models.ForeignKey(
        Device,
        related_name="detailed_port_scans",
        on_delete=models.CASCADE,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="detailed_port_scans",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )
    ports = models.JSONField(default=list)
    open_ports = models.JSONField(default=list, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
    )
    total_ports = models.PositiveIntegerField(default=0)
    scanned_ports = models.PositiveIntegerField(default=0)
    cancel_requested = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    error = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="core_detail_scan_queue_idx"),
            models.Index(fields=["device", "-created_at"], name="core_detail_scan_device_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["device"],
                condition=models.Q(status__in=["queued", "running"]),
                name="one_active_detailed_scan_per_device",
            ),
        ]

    def __str__(self):
        return f"Detailed port scan for {self.device.name} - {self.status}"


class NetworkEvent(models.Model):
    class EventType(models.TextChoices):
        NEW_DEVICE = "new_device", "New device"
        DEVICE_ONLINE = "device_online", "Device online"
        DEVICE_OFFLINE = "device_offline", "Device offline"
        IP_CHANGED = "ip_changed", "IP changed"
        VERSION_AVAILABLE = "version_available", "Version available"
        SPEEDTEST_HEALTH_CHANGED = (
            "speedtest_health_changed",
            "Speedtest health changed",
        )
        PORT_OPENED = "port_opened", "Port opened"
        PORT_CLOSED = "port_closed", "Port closed"
        CONTAINER_DISCOVERED = "container_discovered", "Container discovered"
        CONTAINER_PORT_EXPOSED = "container_port_exposed", "Container port exposed"
        DEVICE_INTERFACES_MERGED = (
            "device_interfaces_merged",
            "Device interfaces merged",
        )
        DEVICE_INTERFACE_SEPARATED = (
            "device_interface_separated",
            "Device interface separated",
        )

    scan_run = models.ForeignKey(
        ScanRun,
        related_name="events",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )
    device = models.ForeignKey(
        Device,
        related_name="events",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    device_port = models.ForeignKey(
        DevicePort,
        related_name="events",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )
    event_type = models.CharField(max_length=32, choices=EventType.choices)
    message = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    notified = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"], name="core_event_created_desc_idx"),
            models.Index(fields=["event_type", "-created_at"], name="core_event_type_created_idx"),
            models.Index(fields=["notified", "-created_at"], name="core_event_notified_idx"),
        ]

    def __str__(self):
        return self.message


class NotificationDelivery(models.Model):
    class Channel(models.TextChoices):
        DISCORD = "discord", "Discord"
        TELEGRAM = "telegram", "Telegram"
        NTFY = "ntfy", "ntfy"
        WEBHOOK = "webhook", "Webhook"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    event = models.ForeignKey(
        NetworkEvent,
        related_name="notifications",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )
    channel = models.CharField(max_length=32, choices=Channel.choices)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    attempts = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"], name="core_notify_created_desc_idx"),
            models.Index(fields=["channel", "-created_at"], name="core_notify_channel_idx"),
            models.Index(fields=["status", "-created_at"], name="core_notify_status_created_idx"),
        ]

    def __str__(self):
        return f"{self.channel} {self.status} - {self.event_id}"


class UserAccess(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        related_name="languard_access",
        on_delete=models.CASCADE,
    )
    can_edit_devices = models.BooleanField(default=True)
    can_edit_home_map = models.BooleanField(default=True)
    can_run_scans = models.BooleanField(default=True)

    class Meta:
        verbose_name = "User access"
        verbose_name_plural = "User access"

    def __str__(self):
        return f"LanGuard access for {self.user}"


class MqttSettings(models.Model):
    """MQTT publishing: saved by the API, with publish state written by the scheduler."""

    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    enabled = models.BooleanField(default=False)
    host = models.CharField(max_length=253, blank=True, default="")
    port = models.PositiveIntegerField(default=1883)
    tls = models.BooleanField(default=False)
    verify_ssl = models.BooleanField(default=True)
    username = models.CharField(max_length=255, blank=True, default="")
    password = models.CharField(max_length=255, blank=True, default="")
    topic_prefix = models.CharField(max_length=64, default="languard")
    discovery = models.BooleanField(default=True)
    discovery_prefix = models.CharField(max_length=64, default="homeassistant")
    include_addresses = models.BooleanField(default=False)
    # Retained topics that may exist on the broker, so they can be cleared later.
    published_topics = models.JSONField(default=list, blank=True)
    last_publish_at = models.DateTimeField(blank=True, null=True)
    last_error = models.CharField(max_length=255, blank=True, default="")
    resync_requested_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = "MQTT settings"
        verbose_name_plural = "MQTT settings"

    def __str__(self):
        return "MQTT settings"

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(singleton_key=1)[0]


class AppSettings(models.Model):
    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    ip_range = models.CharField(max_length=64, default="192.168.1.0/24")
    scan_ranges = models.JSONField(default=default_scan_ranges, blank=True)
    scan_range_labels = models.JSONField(default=default_scan_range_labels, blank=True)
    scan_interval = models.PositiveIntegerField(default=10)
    time_zone = models.CharField(max_length=64, default="UTC")
    version_check_interval = models.PositiveIntegerField(default=21600)
    notifications_enabled = models.BooleanField(default=True)
    discord_enabled = models.BooleanField(default=True)
    discord_webhook = models.URLField(blank=True, default="")
    telegram_enabled = models.BooleanField(default=True)
    telegram_api_url = models.URLField(
        max_length=2048,
        default="https://api.telegram.org",
    )
    telegram_token = models.CharField(max_length=255, blank=True, default="")
    telegram_user_id = models.CharField(max_length=64, blank=True, default="")
    ntfy_enabled = models.BooleanField(default=False)
    ntfy_server_url = models.URLField(max_length=2048, blank=True, default="")
    ntfy_topic = models.CharField(max_length=255, blank=True, default="")
    ntfy_priority = models.PositiveSmallIntegerField(
        choices=(
            (1, "Min"),
            (2, "Low"),
            (3, "Default"),
            (4, "High"),
            (5, "Max"),
        ),
        default=3,
    )
    webhook_enabled = models.BooleanField(default=False)
    webhook_url = models.URLField(max_length=2048, blank=True, default="")
    webhook_secret = models.CharField(max_length=255, blank=True, default="")
    notify_new_devices = models.BooleanField(default=True)
    notify_device_online = models.BooleanField(default=False)
    notify_device_offline = models.BooleanField(default=False)
    notify_port_changes = models.BooleanField(default=False)
    notify_version_updates = models.BooleanField(default=False)
    notify_speedtest_changes = models.BooleanField(default=False)
    last_notified_version = models.CharField(max_length=64, blank=True, default="")
    notification_quiet_hours_enabled = models.BooleanField(default=False)
    notification_quiet_hours_start = models.CharField(max_length=5, default="22:00")
    notification_quiet_hours_end = models.CharField(max_length=5, default="07:00")
    notification_quiet_hours_days = models.JSONField(
        default=default_quiet_hours_days,
        blank=True,
    )
    activity_cleanup_retention_days = models.PositiveIntegerField(default=90)
    adguard_enabled = models.BooleanField(default=False)
    adguard_url = models.URLField(max_length=2048, blank=True, default="")
    adguard_username = models.CharField(max_length=255, blank=True, default="")
    adguard_password = models.CharField(max_length=255, blank=True, default="")
    adguard_sync_interval = models.PositiveIntegerField(default=5)
    adguard_retention_days = models.PositiveIntegerField(default=90)
    adguard_last_sync_at = models.DateTimeField(blank=True, null=True)
    adguard_last_error = models.TextField(blank=True, default="")
    pihole_enabled = models.BooleanField(default=False)
    pihole_url = models.URLField(max_length=2048, blank=True, default="")
    pihole_password = models.CharField(max_length=255, blank=True, default="")
    pihole_sync_interval = models.PositiveIntegerField(default=5)
    pihole_retention_days = models.PositiveIntegerField(default=90)
    pihole_dhcp_enabled = models.BooleanField(default=True)
    pihole_dhcp_create_devices = models.BooleanField(default=False)
    pihole_last_sync_at = models.DateTimeField(blank=True, null=True)
    pihole_last_query_id = models.PositiveBigIntegerField(blank=True, null=True)
    pihole_last_error = models.TextField(blank=True, default="")
    technitium_enabled = models.BooleanField(default=False)
    technitium_url = models.URLField(max_length=2048, blank=True, default="")
    technitium_api_token = models.CharField(max_length=512, blank=True, default="")
    technitium_sync_interval = models.PositiveIntegerField(default=5)
    technitium_retention_days = models.PositiveIntegerField(default=90)
    technitium_dhcp_enabled = models.BooleanField(default=False)
    technitium_dhcp_create_devices = models.BooleanField(default=False)
    technitium_last_sync_at = models.DateTimeField(blank=True, null=True)
    technitium_last_query_at = models.DateTimeField(blank=True, null=True)
    technitium_last_query_row = models.BigIntegerField(blank=True, null=True)
    technitium_last_sync_summary = models.JSONField(default=dict, blank=True)
    technitium_last_error = models.TextField(blank=True, default="")
    dhcp_enabled = models.BooleanField(default=False)
    dhcp_format = models.CharField(
        max_length=16,
        choices=(("dnsmasq", "dnsmasq"), ("kea", "Kea DHCPv4"), ("isc", "ISC DHCPv4")),
        default="dnsmasq",
    )
    dhcp_lease_file = models.CharField(max_length=512, blank=True, default="")
    dhcp_create_devices = models.BooleanField(default=False)
    dhcp_sync_interval = models.PositiveIntegerField(default=5)
    dhcp_last_sync_at = models.DateTimeField(blank=True, null=True)
    dhcp_last_sync_summary = models.JSONField(default=dict, blank=True)
    dhcp_last_error = models.TextField(blank=True, default="")
    asuswrt_enabled = models.BooleanField(default=False)
    asuswrt_url = models.URLField(max_length=2048, blank=True, default="")
    asuswrt_username = models.CharField(max_length=255, blank=True, default="")
    asuswrt_password = models.CharField(max_length=255, blank=True, default="")
    asuswrt_verify_ssl = models.BooleanField(default=True)
    asuswrt_create_devices = models.BooleanField(default=False)
    asuswrt_sync_interval = models.PositiveIntegerField(default=5)
    asuswrt_last_sync_at = models.DateTimeField(blank=True, null=True)
    asuswrt_last_sync_summary = models.JSONField(default=dict, blank=True)
    asuswrt_last_error = models.TextField(blank=True, default="")
    asuswrt_auth_failed = models.BooleanField(default=False)
    openwrt_enabled = models.BooleanField(default=False)
    openwrt_url = models.URLField(max_length=2048, blank=True, default="")
    openwrt_username = models.CharField(max_length=255, blank=True, default="")
    openwrt_password = models.CharField(max_length=255, blank=True, default="")
    openwrt_verify_ssl = models.BooleanField(default=True)
    openwrt_create_devices = models.BooleanField(default=False)
    openwrt_sync_interval = models.PositiveIntegerField(default=5)
    openwrt_last_sync_at = models.DateTimeField(blank=True, null=True)
    openwrt_last_sync_summary = models.JSONField(default=dict, blank=True)
    openwrt_last_error = models.TextField(blank=True, default="")
    openwrt_auth_failed = models.BooleanField(default=False)
    speedtest_tracker_enabled = models.BooleanField(default=False)
    homebox_enabled = models.BooleanField(default=False)
    homebox_url = models.URLField(max_length=2048, blank=True, default="")
    homebox_api_token = models.CharField(max_length=512, blank=True, default="")
    speedtest_tracker_url = models.URLField(max_length=2048, blank=True, default="")
    speedtest_tracker_api_token = models.CharField(max_length=512, blank=True, default="")
    speedtest_last_result_id = models.CharField(max_length=64, blank=True, default="")
    speedtest_last_healthy = models.BooleanField(blank=True, null=True)
    snmp_enabled = models.BooleanField(default=False)
    snmp_community = models.CharField(max_length=255, blank=True, default="")
    home_map_layout = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "App settings"
        verbose_name_plural = "App settings"

    def __str__(self):
        return "LanGuard settings"

    @property
    def effective_scan_ranges(self):
        if isinstance(self.scan_ranges, list):
            ranges = [str(value).strip() for value in self.scan_ranges if str(value).strip()]
            if ranges:
                return ranges
        return [self.ip_range]

    @property
    def effective_scan_range_labels(self):
        stored_labels = self.scan_range_labels if isinstance(self.scan_range_labels, dict) else {}
        return {
            network_range: (
                str(stored_labels.get(network_range) or "").strip()
                or default_scan_range_label(index)
            )
            for index, network_range in enumerate(self.effective_scan_ranges)
        }

    @classmethod
    def load(cls):
        defaults = {
            "ip_range": settings.IP_RANGE,
            "scan_ranges": [settings.IP_RANGE],
            "scan_range_labels": {settings.IP_RANGE: "Primary network"},
            "scan_interval": settings.INTERVAL,
            "time_zone": settings.DEFAULT_APP_TIME_ZONE,
            "version_check_interval": settings.VERSION_CHECK_INTERVAL,
            "notifications_enabled": settings.NOTIFICATIONS_ENABLED,
            "discord_enabled": settings.NOTIFICATIONS_ENABLED,
            "discord_webhook": settings.DISCORD_WEBHOOK or "",
            "telegram_enabled": settings.NOTIFICATIONS_ENABLED,
            "telegram_api_url": settings.TELEGRAM_API_URL,
            "telegram_token": settings.TELEGRAM_TOKEN or "",
            "telegram_user_id": settings.TELEGRAM_USERID or "",
            "ntfy_enabled": False,
            "ntfy_server_url": "",
            "ntfy_topic": "",
            "ntfy_priority": 3,
            "webhook_enabled": False,
            "webhook_url": "",
            "webhook_secret": "",
            "notify_new_devices": "new_device" in settings.NOTIFICATION_EVENT_TYPES,
            "notify_device_online": "device_online" in settings.NOTIFICATION_EVENT_TYPES,
            "notify_device_offline": "device_offline" in settings.NOTIFICATION_EVENT_TYPES,
            "notify_port_changes": any(
                event_type in settings.NOTIFICATION_EVENT_TYPES
                for event_type in ("port_opened", "port_closed")
            ),
            "notify_version_updates": False,
            "notify_speedtest_changes": False,
            "snmp_enabled": False,
            "snmp_community": "",
            "last_notified_version": "",
            "notification_quiet_hours_enabled": False,
            "notification_quiet_hours_start": "22:00",
            "notification_quiet_hours_end": "07:00",
            "notification_quiet_hours_days": default_quiet_hours_days(),
            "activity_cleanup_retention_days": 90,
            "adguard_enabled": False,
            "adguard_url": "",
            "adguard_username": "",
            "adguard_password": "",
            "adguard_sync_interval": 5,
            "adguard_retention_days": 90,
            "adguard_last_sync_at": None,
            "adguard_last_error": "",
            "pihole_enabled": False,
            "pihole_url": "",
            "pihole_password": "",
            "pihole_sync_interval": 5,
            "pihole_retention_days": 90,
            "pihole_dhcp_enabled": True,
            "pihole_dhcp_create_devices": False,
            "pihole_last_sync_at": None,
            "pihole_last_query_id": None,
            "pihole_last_error": "",
            "technitium_enabled": False,
            "technitium_url": "",
            "technitium_api_token": "",
            "technitium_sync_interval": 5,
            "technitium_retention_days": 90,
            "technitium_dhcp_enabled": False,
            "technitium_dhcp_create_devices": False,
            "technitium_last_sync_at": None,
            "technitium_last_query_at": None,
            "technitium_last_query_row": None,
            "technitium_last_sync_summary": {},
            "technitium_last_error": "",
            "speedtest_tracker_enabled": False,
            "speedtest_tracker_url": "",
            "speedtest_tracker_api_token": "",
            "speedtest_last_result_id": "",
            "speedtest_last_healthy": None,
            "home_map_layout": {},
        }
        config, _ = cls.objects.get_or_create(singleton_key=1, defaults=defaults)
        return config
