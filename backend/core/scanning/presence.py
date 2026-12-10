import ipaddress
import logging

from django.conf import settings
from django.utils import timezone
import scapy.all as scapy

from ..database_writes import serialized_database_write
from ..models import Device, NetworkEvent
from .concurrency import concurrent_probes
from .events import create_event
from .ports import normalize_scan_ports, scan_open_ports, sync_device_ports
from .ranges import validate_ip_ranges


LOGGER = logging.getLogger(__name__)


def mark_devices_outside_scan_ranges_offline(previous_ranges, current_ranges, now=None):
    previous_networks = [
        ipaddress.ip_network(network_range, strict=False)
        for network_range in validate_ip_ranges(previous_ranges)
    ]
    current_networks = [
        ipaddress.ip_network(network_range, strict=False)
        for network_range in validate_ip_ranges(current_ranges)
    ]
    if previous_networks == current_networks:
        return 0

    now = now or timezone.now()
    updated_devices = []
    for device in Device.objects.filter(online=True).iterator():
        try:
            address = ipaddress.ip_address(device.ip)
        except ValueError:
            continue
        if not any(address in network for network in previous_networks):
            continue
        if any(address in network for network in current_networks):
            continue

        device.online = False
        device.missed_scans = 0
        set_device_status(
            device,
            Device.Status.OFFLINE,
            Device.StatusSource.NONE,
            "Outside the configured network ranges.",
            now=now,
        )
        updated_devices.append(device)

    if updated_devices:
        Device.objects.bulk_update(
            updated_devices,
            [
                "online",
                "missed_scans",
                "status",
                "status_source",
                "status_reason",
                "last_status_check",
            ],
        )
    return len(updated_devices)

def clear_stale_gateways(gateway_ip):
    if not gateway_ip:
        return 0
    return Device.objects.filter(is_gateway=True).exclude(ip=gateway_ip).update(is_gateway=False)

def should_confirm_offline_with_ports():
    return settings.PORT_SCAN_ENABLED and settings.SCAN_CONFIRM_OFFLINE_WITH_PORTS

def should_confirm_offline_with_icmp():
    return settings.SCAN_CONFIRM_OFFLINE_WITH_ICMP

def status_reason(source, detail=""):
    labels = {
        Device.StatusSource.ARP: "Responded to ARP discovery",
        Device.StatusSource.LOCAL: "Detected on the local scanner interface",
        Device.StatusSource.PORT: "Responded on open ports",
        Device.StatusSource.ICMP: "Responded to ICMP ping",
        Device.StatusSource.UNIFI: "Reported connected by UniFi",
        Device.StatusSource.OMADA: "Reported connected by Omada",
        Device.StatusSource.ROUTEROS: "Reported reachable or associated by RouterOS",
        Device.StatusSource.OPNSENSE: "Recently confirmed in the OPNsense ARP table",
        Device.StatusSource.PFSENSE: "Recently confirmed in the pfSense ARP table",
        Device.StatusSource.RECENT: "Recently seen during scan grace period",
        Device.StatusSource.NONE: "No discovery signal responded",
    }
    reason = labels.get(source, "")
    if detail:
        return f"{reason}: {detail}" if reason else detail
    return reason

def set_device_status(device, status_value, source, reason="", now=None):
    now = now or timezone.now()
    device.status = status_value
    device.status_source = source
    device.status_reason = reason or status_reason(source)
    device.last_status_check = now

def is_mobile_device(device):
    return device.icon in {"phone", "tablet", "smart-watch"}

def is_sleeping_device(device):
    return device.icon in {
        "blinds",
        "ceiling-light",
        "desk-lamp",
        "led-strip",
        "light",
        "shutter",
        "temperature-humidity-sensor",
        "thermostat",
    }

def offline_miss_limit(device):
    if is_mobile_device(device):
        return settings.SCAN_MOBILE_OFFLINE_AFTER_MISSES
    if is_sleeping_device(device):
        return settings.SCAN_SLEEPING_OFFLINE_AFTER_MISSES
    return settings.SCAN_OFFLINE_AFTER_MISSES

def offline_confirmation_ports(device):
    configured_ports = normalize_scan_ports()
    known_open_ports = list(
        device.ports.filter(open=True)
        .order_by("port")
        .values_list("port", flat=True)
    )
    confirmation_ports = []

    for port in configured_ports + known_open_ports:
        if port in confirmation_ports:
            continue
        if len(confirmation_ports) >= settings.PORT_SCAN_MAX_PORTS:
            break
        confirmation_ports.append(port)

    return confirmation_ports

def icmp_responds(ip):
    if not should_confirm_offline_with_icmp():
        return False

    try:
        packet = scapy.IP(dst=ip) / scapy.ICMP()
        return scapy.sr1(packet, timeout=settings.SCAN_ICMP_TIMEOUT, verbose=False) is not None
    except Exception as exc:
        LOGGER.debug("ICMP confirmation failed for %s: %s", ip, exc)
        return False

def prepare_port_confirmation(device):
    """Return the port check that confirms whether a missing device is offline.

    The database is read here, so the returned probe can run on a worker thread.
    """
    ip = device.ip
    ports = offline_confirmation_ports(device) if should_confirm_offline_with_ports() else None

    def probe():
        if ports is None:
            return None
        try:
            return scan_open_ports(ip, ports=ports)
        except OSError as exc:
            LOGGER.debug("Port confirmation failed for %s: %s", ip, exc)
            return None

    return probe

def keep_online_if_ports_respond(device, open_ports, scan_run=None, now=None):
    if open_ports is None:
        return False

    now = now or timezone.now()
    device.last_port_scan = now
    if not open_ports:
        device.save(update_fields=["last_port_scan"])
        return False

    device.online = True
    device.missed_scans = 0
    device.lastseen = now
    port_list = ", ".join(f"tcp/{port['port']}" for port in open_ports)
    set_device_status(
        device,
        Device.Status.ONLINE,
        Device.StatusSource.PORT,
        status_reason(Device.StatusSource.PORT, port_list),
        now=now,
    )
    device.save(
        update_fields=[
            "online",
            "missed_scans",
            "lastseen",
            "last_port_scan",
            "status",
            "status_source",
            "status_reason",
            "last_status_check",
        ]
    )
    sync_device_ports(device, open_ports, scan_run=scan_run)
    return True

def keep_online_if_icmp_responds(device, responds, now=None):
    if not responds:
        return False

    now = now or timezone.now()
    device.online = True
    device.missed_scans = 0
    device.lastseen = now
    set_device_status(
        device,
        Device.Status.ONLINE,
        Device.StatusSource.ICMP,
        now=now,
    )
    device.save(
        update_fields=[
            "online",
            "missed_scans",
            "lastseen",
            "status",
            "status_source",
            "status_reason",
            "last_status_check",
        ]
    )
    return True

def mark_missing_devices_offline(online_macs, scan_run=None, ip_ranges=None, observed_since=None):
    offline_devices = list(
        Device.objects.exclude(mac__in=online_macs).filter(online=True, archived=False)
    )
    networks = [
        ipaddress.ip_network(network_range, strict=False)
        for network_range in validate_ip_ranges(ip_ranges)
    ] if ip_ranges else []
    if networks:
        offline_devices = [
            device for device in offline_devices if _in_networks(device.ip, networks)
        ]
    due_ids = {
        device.pk
        for device in offline_devices
        if device.missed_scans + 1 >= offline_miss_limit(device)
    }
    port_checks = [
        prepare_port_confirmation(device)
        for device in offline_devices
        if device.pk in due_ids
    ]
    # Confirmation checks use the network, so they run before taking the write lock.
    with concurrent_probes(port_checks) as port_results:
        for device in offline_devices:
            probe = None
            if device.pk in due_ids:
                open_ports = next(port_results)
                # ICMP stays on this thread: it is quick, and Scapy shares global state.
                probe = open_ports, False if open_ports else icmp_responds(device.ip)
            with serialized_database_write():
                _record_missed_scan(device.pk, probe, scan_run, observed_since)

def _in_networks(ip, networks):
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(address in network for network in networks)

def _record_missed_scan(device_id, probe, scan_run, observed_since):
    # Read again: the device may have changed since the scan listed it.
    device = Device.objects.filter(pk=device_id, online=True, archived=False).first()
    if not device:
        return
    if observed_since and any(
        seen and seen >= observed_since
        for seen in (device.lastseen, device.last_status_check)
    ):
        return

    now = timezone.now()
    device.missed_scans += 1
    miss_limit = offline_miss_limit(device)
    if device.missed_scans < miss_limit:
        status_value = (
            Device.Status.SLEEPING
            if is_sleeping_device(device)
            else Device.Status.RECENTLY_SEEN
        )
        set_device_status(
            device,
            status_value,
            Device.StatusSource.RECENT,
            f"Missed {device.missed_scans}/{miss_limit} scans; keeping device in grace period.",
            now=now,
        )
        device.save(
            update_fields=[
                "missed_scans",
                "status",
                "status_source",
                "status_reason",
                "last_status_check",
            ]
        )
        return

    if probe is None:
        # The limit changed during the scan; confirm on the next one.
        return
    open_ports, responds_to_icmp = probe
    if keep_online_if_ports_respond(device, open_ports, scan_run=scan_run, now=now):
        return
    if keep_online_if_icmp_responds(device, responds_to_icmp, now=now):
        return

    device.online = False
    set_device_status(
        device,
        Device.Status.OFFLINE,
        Device.StatusSource.NONE,
        f"No discovery signal after {device.missed_scans} missed scans.",
        now=now,
    )
    device.save(
        update_fields=[
            "online",
            "missed_scans",
            "status",
            "status_source",
            "status_reason",
            "last_status_check",
        ]
    )
    create_event(
        NetworkEvent.EventType.DEVICE_OFFLINE,
        device=device,
        scan_run=scan_run,
        message=f"{device.name} went offline",
    )
