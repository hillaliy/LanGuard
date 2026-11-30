from django.apps import AppConfig
from django.db.backends.signals import connection_created
from django.db.models.signals import post_save


def configure_sqlite_connection(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return

    timeout_seconds = connection.settings_dict.get("OPTIONS", {}).get("timeout", 30)
    with connection.cursor() as cursor:
        cursor.execute(f"PRAGMA busy_timeout = {int(timeout_seconds) * 1000}")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA synchronous = NORMAL")


def revoke_tokens_after_password_change(sender, instance, created, **kwargs):
    # `_password` is only set when a new password was chosen, not on hash upgrades.
    if created or getattr(instance, "_password", None) is None:
        return
    from rest_framework.authtoken.models import Token

    Token.objects.filter(user=instance).delete()


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'

    def ready(self):
        connection_created.connect(
            configure_sqlite_connection,
            dispatch_uid="core.configure_sqlite_connection",
        )
        post_save.connect(
            revoke_tokens_after_password_change,
            sender="auth.User",
            dispatch_uid="core.revoke_tokens_after_password_change",
        )
