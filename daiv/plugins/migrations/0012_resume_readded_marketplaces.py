from django.db import migrations


def repository(url):
    return url.partition("://")[2].removesuffix(".git")


def is_recorded_by(marketplace, plugin):
    if plugin.marketplace_repository_id:
        recorded = (plugin.marketplace_platform, plugin.marketplace_repository_id)
        return recorded == (marketplace.repository_platform, marketplace.repository_id)
    return repository(plugin.marketplace_url) == repository(marketplace.url)


def resume(apps, schema_editor):
    """Link the plugins of a removed marketplace to the one an admin added since with its name and repository."""
    Plugin = apps.get_model("plugins", "Plugin")
    Marketplace = apps.get_model("plugins", "Marketplace")
    marketplaces = {marketplace.name: marketplace for marketplace in Marketplace.objects.defer("document")}
    for plugin in Plugin.objects.filter(marketplace=None).exclude(marketplace_name=""):
        marketplace = marketplaces.get(plugin.marketplace_name)
        if marketplace is not None and is_recorded_by(marketplace, plugin):
            Plugin.objects.filter(pk=plugin.pk).update(marketplace=marketplace, marketplace_url=marketplace.url)


class Migration(migrations.Migration):
    dependencies = [("plugins", "0011_marketplace_plugin_updates")]

    operations = [migrations.RunPython(resume, migrations.RunPython.noop)]
