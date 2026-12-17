import signal
from io import StringIO
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.sites.models import Site
from django.core.management import call_command
from django.core.management.base import CommandError

import pytest
from pydantic import HttpUrl

from core.conf import settings as core_settings


class TestDbWorker:
    def test_it_is_the_db_worker_command_django_admin_runs(self):
        from django.core.management import get_commands

        assert get_commands()["db_worker"] == "core"

    @staticmethod
    def _worker():
        from core.management.commands.db_worker import Worker

        return Worker(
            queue_names=["*"],
            interval=1,
            batch=False,
            backend_name="default",
            startup_delay=False,
            max_tasks=None,
            worker_id="w",
            excluded_queue_names=[],
        )

    def test_its_worker_tells_the_running_task_of_a_shutdown_and_still_finishes_it(self, worker_shutdown):
        worker = self._worker()
        worker.running_task = True

        worker.shutdown(signal.SIGTERM, None)

        assert worker_shutdown.requested()
        assert worker.running is False

    def test_its_worker_keeps_saying_it_is_alive_while_it_runs(self, monkeypatch):
        from django_tasks_db.management.commands import db_worker as upstream

        from core import worker_liveness

        start, upstream_run = Mock(), Mock()
        monkeypatch.setattr(worker_liveness, "start", start)
        monkeypatch.setattr(upstream.Worker, "run", upstream_run)

        self._worker().run()

        start.assert_called_once_with("w")
        upstream_run.assert_called_once()

    @pytest.mark.django_db
    def test_its_worker_runs_each_task_in_the_time_zone_saved_by_then(
        self, monkeypatch, django_capture_on_commit_callbacks
    ):
        from django.utils import timezone

        from django_tasks_db.management.commands import db_worker as upstream

        from core.models import SiteConfiguration

        zones = []
        monkeypatch.setattr(
            upstream.Worker, "run_task", lambda worker, result: zones.append(timezone.get_current_timezone())
        )
        worker = self._worker()
        config = SiteConfiguration.objects.get_instance()

        for zone in ("Europe/Berlin", "Asia/Tokyo"):
            config.time_zone = zone
            with django_capture_on_commit_callbacks(execute=True):
                config.save()
            worker.run_task(Mock())

        assert zones == [ZoneInfo("Europe/Berlin"), ZoneInfo("Asia/Tokyo")]
        assert timezone.get_current_timezone() == ZoneInfo("Europe/Lisbon")

    def test_its_worker_runs_a_task_in_the_default_zone_when_the_cache_is_down(self, monkeypatch, caplog):
        from django.utils import timezone

        from django_tasks_db.management.commands import db_worker as upstream

        from core.models import SiteConfiguration

        zones = []
        monkeypatch.setattr(
            upstream.Worker, "run_task", lambda worker, result: zones.append(timezone.get_current_timezone())
        )

        with patch.object(SiteConfiguration, "_fetch_from_cache_or_db", side_effect=ConnectionError("cache down")):
            self._worker().run_task(Mock())

        assert zones == [timezone.get_default_timezone()]
        assert "Could not read the instance's time zone" in caplog.text

    def test_the_command_runs_that_worker(self, monkeypatch):
        from django_tasks_db.management.commands import db_worker as upstream

        from core.management.commands.db_worker import Command, Worker

        ran = Mock()
        monkeypatch.setattr(Command, "configure_logging", Mock())
        monkeypatch.setattr(Worker, "configure_signals", Mock())
        monkeypatch.setattr(Worker, "run", lambda worker: ran(type(worker)))

        Command().handle(
            verbosity=1,
            queue_name="*",
            interval=1,
            batch=True,
            backend_name="default",
            startup_delay=False,
            reload=False,
            max_tasks=None,
            worker_id="w",
            exclude_queues="",
        )

        ran.assert_called_once_with(Worker)
        assert upstream.Worker is not Worker


@pytest.mark.django_db
class TestSetupDefaultSite:
    def test_default_port_sets_the_bare_host(self, monkeypatch):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daiv.example.com"))
        call_command("setup_default_site")
        site = Site.objects.get(pk=settings.SITE_ID)
        assert site.domain == "daiv.example.com"
        assert site.name == "DAIV"

    def test_other_port_is_kept(self, monkeypatch):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daiv.example.com:8443"))
        call_command("setup_default_site")
        assert Site.objects.get(pk=settings.SITE_ID).domain == "daiv.example.com:8443"

    def test_missing_default_site_asks_for_migrate(self, monkeypatch):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daiv.example.com"))
        Site.objects.filter(pk=settings.SITE_ID).delete()
        with pytest.raises(CommandError, match="Run 'migrate' first"):
            call_command("setup_default_site")

    def test_url_without_host_is_rejected(self, monkeypatch):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", Mock(host=None, port=None))
        before = Site.objects.values("domain", "name").get(pk=settings.SITE_ID)
        with pytest.raises(CommandError, match="no valid host"):
            call_command("setup_default_site")
        # Nothing was written: the default row keeps its domain and name.
        assert Site.objects.values("domain", "name").get(pk=settings.SITE_ID) == before

    def test_prints_success_message(self, monkeypatch, capsys):
        monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daiv.example.com:8443"))
        call_command("setup_default_site")
        assert "Default site updated: domain=daiv.example.com:8443, name=DAIV" in capsys.readouterr().out


@pytest.mark.django_db
class TestReencryptSecrets:
    @staticmethod
    def _fernet_provider(slug: str, api_key: str):
        from core.encryption import FERNET
        from core.models import Provider, ProviderType

        provider = Provider(slug=slug, display_name=slug, provider_type=ProviderType.OPENAI)
        with patch.object(core_settings, "ENCRYPTION_ALGORITHM", FERNET):
            provider.api_key = api_key
        provider.save()
        return provider

    def test_it_rewrites_fernet_values_with_aes256gcm(self):
        from core.encryption import AES256GCM, encryption_algorithm

        provider = self._fernet_provider("reencrypt", "sk-secret")

        call_command("reencrypt_secrets", stdout=StringIO())

        provider.refresh_from_db()
        assert encryption_algorithm(provider._api_key_encrypted) == AES256GCM
        assert provider.api_key == "sk-secret"

    def test_dry_run_writes_nothing(self):
        provider = self._fernet_provider("reencrypt-dry", "sk-secret")
        before = provider._api_key_encrypted

        out = StringIO()
        call_command("reencrypt_secrets", "--dry-run", stdout=out)

        provider.refresh_from_db()
        assert provider._api_key_encrypted == before
        assert "Would re-encrypt" in out.getvalue()

    def test_values_already_in_the_target_format_are_kept(self):
        from core.models import Provider, ProviderType

        provider = Provider.objects.create(slug="reencrypt-new", display_name="n", provider_type=ProviderType.OPENAI)
        provider.api_key = "sk-secret"
        provider.save()
        before = provider._api_key_encrypted

        call_command("reencrypt_secrets", stdout=StringIO())

        provider.refresh_from_db()
        assert provider._api_key_encrypted == before

    def test_unreadable_values_are_reported_and_left_alone(self):
        from core.models import Provider, ProviderType

        provider = Provider.objects.create(
            slug="reencrypt-bad", display_name="b", provider_type=ProviderType.OPENAI, _api_key_encrypted="garbage"
        )

        err = StringIO()
        call_command("reencrypt_secrets", stdout=StringIO(), stderr=err)

        provider.refresh_from_db()
        assert provider._api_key_encrypted == "garbage"
        assert f"core.Provider._api_key_encrypted pk={provider.pk}" in err.getvalue()
