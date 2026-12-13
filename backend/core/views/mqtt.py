import re

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework import permissions, serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from ..database_writes import DatabaseWriteBusy, serialized_database_write
from ..datetime_utils import utc_isoformat
from ..integrations.mqtt import MqttError, test_broker
from ..models import MqttSettings
from ..user_messages import error_response, success_response


class MqttCredentials(serializers.Serializer):
    host = serializers.CharField(max_length=253, allow_blank=True)
    port = serializers.IntegerField(min_value=1, max_value=65535)
    tls = serializers.BooleanField()
    verify_ssl = serializers.BooleanField()
    username = serializers.CharField(max_length=255, allow_blank=True, trim_whitespace=False)
    password = serializers.CharField(max_length=255, required=False, allow_blank=True,
                                     write_only=True, trim_whitespace=False)

    def validate_host(self, value):
        if value and not re.fullmatch(r"[A-Za-z0-9._-]+|[0-9A-Fa-f:]+", value):
            raise serializers.ValidationError("Enter a hostname or IP address, without a scheme or port.")
        return value


class MqttSettingsSerializer(MqttCredentials):
    enabled = serializers.BooleanField()
    topic_prefix = serializers.CharField(max_length=64)
    discovery = serializers.BooleanField()
    discovery_prefix = serializers.CharField(max_length=64)
    include_addresses = serializers.BooleanField()

    def _topic(self, value):
        if not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*", value):
            raise serializers.ValidationError("Use letters, numbers, - and _, with / between levels.")
        return value

    validate_topic_prefix = _topic
    validate_discovery_prefix = _topic

    def validate(self, attrs):
        if attrs["enabled"] and not attrs["host"]:
            raise serializers.ValidationError({"host": "Enter the MQTT broker address."})
        return attrs


def mqtt_status(config):
    return {
        **{field: getattr(config, field) for field in (
            "enabled", "host", "port", "tls", "verify_ssl", "username",
            "topic_prefix", "discovery", "discovery_prefix", "include_addresses",
        )},
        "has_password": bool(config.password),
        "configured": bool(config.host),
        "last_publish_at": utc_isoformat(config.last_publish_at) if config.last_publish_at else None,
        "last_error": config.last_error,
    }


def _password(config, data):
    """Return the password to use; a saved one is never sent somewhere new."""
    if not data["username"]:
        return ""
    if data.get("password"):
        return data["password"]
    changed = any(data[field] != getattr(config, field) for field in ("host", "port", "username"))
    weakened = (config.tls and not data["tls"]) or (config.verify_ssl and not data["verify_ssl"])
    if config.password and (changed or weakened):
        raise serializers.ValidationError({
            "password": "Re-enter the password when changing the broker, username or TLS protection.",
        })
    return config.password


def _busy():
    return error_response("MQTT settings busy", "A database write is already in progress.",
                          response_status=status.HTTP_409_CONFLICT)


@extend_schema(request=MqttSettingsSerializer, responses=OpenApiTypes.OBJECT)
@api_view(["GET", "PUT"])
@permission_classes([permissions.IsAdminUser])
def mqtt_settings(request):
    if request.method == "GET":
        return Response({"data": mqtt_status(MqttSettings.load())})
    serializer = MqttSettingsSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = dict(serializer.validated_data)
    try:
        with serialized_database_write(timeout=2), transaction.atomic():
            config = MqttSettings.load()
            data["password"] = _password(config, data)
            for field, value in data.items():
                setattr(config, field, value)
            config.last_error = ""
            # Publish state belongs to the scheduler and is left untouched.
            config.save(update_fields=[*data, "last_error"])
    except DatabaseWriteBusy:
        return _busy()
    return success_response(mqtt_status(config), "MQTT settings saved",
                            "The scheduler applies them within a few seconds.")


@extend_schema(request=MqttCredentials, responses=OpenApiTypes.OBJECT)
@api_view(["POST"])
@permission_classes([permissions.IsAdminUser])
def mqtt_test(request):
    serializer = MqttCredentials(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = dict(serializer.validated_data)
    if not data["host"]:
        raise serializers.ValidationError({"host": "Enter the MQTT broker address."})
    config = MqttSettings.load()
    data["password"] = _password(config, data)
    try:
        test_broker(MqttSettings(**data))
    except MqttError as exc:
        return error_response("Connection failed", str(exc), response_status=status.HTTP_502_BAD_GATEWAY)
    return success_response({"connected": True}, "MQTT connected", "The broker accepted the connection.")


@extend_schema(request=None, responses=OpenApiTypes.OBJECT)
@api_view(["POST"])
@permission_classes([permissions.IsAdminUser])
def mqtt_republish(request):
    try:
        with serialized_database_write(timeout=2):
            updated = MqttSettings.objects.filter(enabled=True).update(resync_requested_at=timezone.now())
    except DatabaseWriteBusy:
        return _busy()
    if not updated:
        return error_response("MQTT is disabled", "Enable MQTT publishing first.",
                              response_status=status.HTTP_400_BAD_REQUEST)
    return success_response({"requested": True}, "Republish requested",
                            "The scheduler publishes every device again within a few seconds.")
