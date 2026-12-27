from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


def _on_post_migrate(sender, **kwargs):
    from plugins.upgrades import SkippedServersUpgrade

    SkippedServersUpgrade().run()


class PluginsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "plugins"
    verbose_name = _("Plugins")

    def ready(self) -> None:
        from django.db.models.signals import post_migrate

        from plugins import signals  # noqa: F401

        post_migrate.connect(_on_post_migrate, sender=self)
