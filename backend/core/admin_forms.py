from django import forms
from django.utils.html import format_html

APP_SETTINGS_SECRETS = (
    "discord_webhook",
    "telegram_token",
    "webhook_secret",
    "snmp_community",
    "adguard_password",
    "pihole_password",
    "technitium_api_token",
    "asuswrt_password",
    "openwrt_password",
    "homebox_api_token",
    "speedtest_tracker_api_token",
)


class SecretInput(forms.PasswordInput):
    """Never sends the saved value to the browser; blank keeps it."""

    is_saved = False

    def render(self, name, value, attrs=None, renderer=None):
        field = super().render(name, value, {**(attrs or {}), "autocomplete": "new-password"}, renderer)
        if not self.is_saved:
            return format_html(
                '<span class="lg-secret">{}<span class="lg-secret-note">Not set.</span></span>', field,
            )
        return format_html(
            '<span class="lg-secret">{}'
            '<span class="lg-secret-note">A value is saved. Leave blank to keep it.</span>'
            '<label><input type="checkbox" name="{}-clear"> Remove saved value</label></span>',
            field, name,
        )

    def value_from_datadict(self, data, files, name):
        """Return the new value, "" to remove the saved one, or None to keep it."""
        value = data.get(name)
        if value:
            return value
        return "" if data.get(f"{name}-clear") else None

    def value_omitted_from_data(self, data, files, name):
        # The model default must never replace a secret that was left alone.
        return False


class AppSettingsForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in APP_SETTINGS_SECRETS:
            field = self.fields.get(name)
            if field is None:
                continue
            field.widget = SecretInput(attrs={"class": "vTextField"})
            field.widget.is_saved = bool(getattr(self.instance, name))
            field.has_changed = lambda initial, data: data is not None and data != (initial or "")

    def clean(self):
        cleaned = super().clean()
        for name in APP_SETTINGS_SECRETS:
            if name not in self.fields or name in self.errors:
                continue
            submitted = self.fields[name].widget.value_from_datadict(
                self.data, self.files, self.add_prefix(name),
            )
            if submitted is None:
                cleaned[name] = getattr(self.instance, name)
        return cleaned
