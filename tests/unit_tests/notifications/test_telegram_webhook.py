from __future__ import annotations

import json
import time

from django.urls import reverse

import httpx
import pytest
from notifications.api.telegram_handlers import (
    MSG_ACCOUNT_UNAVAILABLE,
    MSG_BARE_START,
    MSG_CONNECTED,
    MSG_LINK_EXPIRED,
    MSG_PRIVATE_ONLY,
)
from notifications.choices import ChannelType
from notifications.models import UserChannelBinding
from notifications.telegram.tokens import TOKEN_TTL_SECONDS, mint_token
from notifications.telegram_bindings import bind_chat, binding_state_for_pk, unverify_binding
from pydantic import SecretStr

from accounts.models import Role, User
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.translation_stub import catalog

pytestmark = pytest.mark.django_db

SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"  # noqa: S105 — a header name, not a secret
URL = "/api/notifications/callbacks/telegram/"
URL_NO_SLASH = "/api/notifications/callbacks/telegram"
SEND_MESSAGE_URL = "https://api.telegram.org/bot123:ABC/sendMessage"


def _post(client, payload, *, secret="s3cret", url=URL):  # noqa: S107 — matches the telegram_configured fixture
    headers = {} if secret is None else {SECRET_HEADER: secret}
    return client.post(url, data=json.dumps(payload), content_type="application/json", headers=headers)


def _start(token="", chat_id=555, chat_type="private", username="alice"):
    text = f"/start {token}".strip()
    return {
        "update_id": 1,
        "message": {"message_id": 1, "chat": {"id": chat_id, "type": chat_type, "username": username}, "text": text},
    }


def _stop(chat_id=555):
    return {"update_id": 2, "message": {"message_id": 2, "chat": {"id": chat_id, "type": "private"}, "text": "/stop"}}


@pytest.fixture(autouse=True)
def _swallow_replies(request, httpx_mock):
    """Every reply is a best-effort sendMessage; let them all succeed silently.

    Tests marked ``own_replies`` opt out: pytest-httpx serves the first *not yet called* matching
    response, so this blanket one would shadow whatever such a test registers.
    """
    if request.node.get_closest_marker("own_replies"):
        return
    httpx_mock.add_response(
        method="POST",
        url=SEND_MESSAGE_URL,
        json={"ok": True, "result": {"message_id": 1}},
        status_code=200,
        is_optional=True,
        is_reusable=True,
    )


def _token_for(user):
    address, verified_at = binding_state_for_pk(user.pk)
    return mint_token(user.pk, address=address, verified_at=verified_at)


def _last_reply(httpx_mock) -> dict:
    """The JSON body of the most recent sendMessage."""
    return json.loads(httpx_mock.get_requests(url=SEND_MESSAGE_URL)[-1].content)


class TestRouteRegistration:
    def test_the_canonical_reverse_is_the_trailing_slash_variant(self):
        # sync_telegram registers this exact URL with Telegram; both variants accept posts.
        assert reverse("api:telegram_callback") == URL


@pytest.mark.usefixtures("telegram_configured")
class TestSecret:
    def test_correct_secret_is_accepted(self, client, member_user):
        assert _post(client, _start(_token_for(member_user))).status_code == 204

    def test_wrong_secret_is_401(self, client, member_user):
        assert _post(client, _start(_token_for(member_user)), secret="nope").status_code == 401  # noqa: S106

    def test_missing_header_is_401(self, client, member_user):
        assert _post(client, _start(_token_for(member_user)), secret=None).status_code == 401

    def test_a_non_ascii_header_is_401_not_a_500(self, client):
        # hmac.compare_digest raises TypeError on a non-ASCII str, and every header byte above
        # 0x7F decodes into one — so comparing the str form answers a crafted header with a 500.
        assert _post(client, _stop(), secret="s3crét").status_code == 401  # noqa: S106

    def test_both_trailing_slash_variants_accept_the_post(self, client, member_user):
        assert _post(client, _start(_token_for(member_user)), url=URL_NO_SLASH).status_code == 204
        assert _post(client, _stop(), url=URL).status_code == 204


class TestBlankSecretFailsClosed:
    def test_blank_stored_secret_rejects_every_update(self, client, site_settings_override):
        # /stop carries no token, so a fail-open route would let anyone who can reach it unbind
        # users by guessing chat ids.

        site_settings_override(telegram_webhook_secret=None, telegram_enabled=True)
        assert _post(client, _stop(), secret="anything").status_code == 401  # noqa: S106
        assert _post(client, _stop(), secret=None).status_code == 401


@pytest.mark.usefixtures("telegram_configured")
class TestStart:
    def test_a_valid_token_binds_the_chat(self, client, member_user):
        assert _post(client, _start(_token_for(member_user))).status_code == 204
        binding = UserChannelBinding.objects.get(user=member_user, channel_type=ChannelType.TELEGRAM)
        assert binding.address == "555"
        assert binding.is_verified is True
        assert binding.extra_config == {"handle": "alice"}

    def test_an_expired_token_replies_without_a_4xx(self, client, member_user, httpx_mock):
        # Telegram retries non-2xx and eventually disables a webhook that keeps failing.
        stale = mint_token(member_user.pk, address="", verified_at="", now=int(time.time()) - TOKEN_TTL_SECONDS - 1)
        assert _post(client, _start(stale)).status_code == 204
        assert _last_reply(httpx_mock) == {"chat_id": 555, "text": str(MSG_LINK_EXPIRED)}
        assert not UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()

    def test_a_bare_start_replies_with_guidance_and_binds_nothing(self, client, httpx_mock):
        assert _post(client, _start("")).status_code == 204
        assert _last_reply(httpx_mock) == {"chat_id": 555, "text": str(MSG_BARE_START)}
        assert not UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()

    def test_a_group_chat_start_refuses(self, client, member_user, httpx_mock):
        # Binding a room would make it the recipient of one account's notifications.
        payload = _start(_token_for(member_user), chat_id=-1001234, chat_type="supergroup")
        assert _post(client, payload).status_code == 204
        assert _last_reply(httpx_mock) == {"chat_id": -1001234, "text": str(MSG_PRIVATE_ONLY)}
        assert not UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()

    def test_a_token_minted_before_a_bind_stops_working_after_it(self, client, member_user):
        token = _token_for(member_user)
        assert _post(client, _start(token)).status_code == 204
        # verified_at has moved, so replaying the same link is inert.
        UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).update(address="999")
        assert _post(client, _start(token, chat_id=777)).status_code == 204
        rows = UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM)
        assert set(rows.values_list("address", flat=True)) == {"999"}

    def test_a_reconnect_from_a_new_chat_replaces_the_old_binding(self, client, member_user):
        bind_chat(member_user, chat_id="111", handle="old")
        assert _post(client, _start(_token_for(member_user), chat_id=222)).status_code == 204
        rows = UserChannelBinding.objects.filter(user=member_user, channel_type=ChannelType.TELEGRAM)
        assert [r.address for r in rows] == ["222"]

    def test_a_deactivated_account_is_told_so_rather_than_to_try_again(self, client, member_user, httpx_mock, caplog):
        # A token lives 600s, so deactivation inside that window is the live case. "Link
        # expired" would send the user round a loop that can never succeed.
        token = _token_for(member_user)
        member_user.is_active = False
        member_user.save()
        with caplog.at_level("DEBUG", logger="daiv.notifications"):
            assert _post(client, _start(token)).status_code == 204
        assert _last_reply(httpx_mock) == {"chat_id": 555, "text": str(MSG_ACCOUNT_UNAVAILABLE)}
        assert not UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()
        assert any(r.levelname == "WARNING" and "no active user" in r.getMessage() for r in caplog.records)

    def test_a_tampered_token_is_reported_distinctly_from_an_expired_one(self, client, member_user, caplog):
        # Same reply to the user, but a MAC failure at scale means SECRET_KEY drift, not
        # mistimed links — so it must not be indistinguishable in the log.
        good = _token_for(member_user)
        tampered = ("B" if good[0] != "B" else "C") + good[1:]
        with caplog.at_level("DEBUG", logger="daiv.notifications"):
            assert _post(client, _start(tampered)).status_code == 204
        assert any(r.levelname == "WARNING" and "MAC/state check" in r.getMessage() for r in caplog.records)

    def test_a_start_from_a_chat_bound_to_another_account_repoints_it(self, client, member_user):
        other = User.objects.create_user(
            username="other",
            email="other@test.com",
            password="testpass123",  # noqa: S106
            role=Role.MEMBER,
        )
        bind_chat(other, chat_id="555", handle="bob")
        assert _post(client, _start(_token_for(member_user))).status_code == 204
        rows = UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM, address="555")
        assert [r.user_id for r in rows] == [member_user.pk]


@pytest.mark.usefixtures("telegram_configured")
class TestTheHandshakeLoopCloses:
    """The Connect view mints and the webhook verifies, each resolving binding state itself.

    Every other test here mints with the harness's own ``_token_for``, so nothing else notices
    if the two sides stop agreeing on what goes into the HMAC.
    """

    def _connect(self, member_client) -> str:
        response = member_client.post(reverse("notifications:telegram_connect"))
        assert response.status_code == 302
        return response.url.split("start=")[1]

    def test_the_token_the_connect_view_mints_is_accepted_by_the_webhook(self, client, member_client, member_user):
        assert _post(client, _start(self._connect(member_client))).status_code == 204
        assert UserChannelBinding.objects.filter(user=member_user, channel_type=ChannelType.TELEGRAM).exists()

    def test_a_reconnect_works_while_a_binding_already_exists(self, client, member_client, member_user, httpx_mock):
        # The case a state-blind mint site would break: unverified after a block, the user
        # presses Connect again, and the token has to verify against the *existing* row.
        bind_chat(member_user, chat_id="555", handle="alice")
        unverify_binding(member_user.pk, "555")

        assert _post(client, _start(self._connect(member_client))).status_code == 204
        binding = UserChannelBinding.objects.get(user=member_user, channel_type=ChannelType.TELEGRAM)
        assert binding.is_verified is True
        assert _last_reply(httpx_mock) == {"chat_id": 555, "text": str(MSG_CONNECTED)}


@pytest.mark.usefixtures("telegram_configured")
class TestStop:
    def test_stop_unbinds_the_sending_chat(self, client, member_user):
        bind_chat(member_user, chat_id="555", handle="alice")
        assert _post(client, _stop()).status_code == 204
        assert not UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()

    def test_stop_from_an_unbound_chat_is_a_no_op(self, client):
        assert _post(client, _stop(chat_id=999)).status_code == 204


@pytest.mark.usefixtures("telegram_configured")
class TestReplyDelivery:
    """The reply is best-effort: it must land on the happy path and never fail the update."""

    @pytest.mark.own_replies
    def test_the_confirmation_reaches_the_chat(self, client, member_user, httpx_mock):
        # A non-optional response, so a route that stopped replying fails at fixture teardown.
        httpx_mock.add_response(method="POST", url=SEND_MESSAGE_URL, json={"ok": True, "result": {"message_id": 1}})
        assert _post(client, _start(_token_for(member_user))).status_code == 204
        assert _last_reply(httpx_mock) == {"chat_id": 555, "text": str(MSG_CONNECTED)}

    @pytest.mark.own_replies
    @pytest.mark.parametrize("failure", ["transport", "http_500"])
    def test_a_failing_reply_still_lets_the_bind_land(self, client, member_user, httpx_mock, failure):
        # The broad catch in _reply is the only thing between a Bot API outage and the
        # retry-storm-then-webhook-disabled outcome. The two cases reach it as different
        # exception types: httpx raises the transport error, TGClient.call wraps the 5xx.
        if failure == "transport":
            httpx_mock.add_exception(httpx.ConnectError("no route to host"), method="POST", url=SEND_MESSAGE_URL)
        else:
            httpx_mock.add_response(
                method="POST",
                url=SEND_MESSAGE_URL,
                json={"ok": False, "error_code": 500, "description": "busy"},
                status_code=500,
            )
        assert _post(client, _start(_token_for(member_user))).status_code == 204
        binding = UserChannelBinding.objects.get(user=member_user, channel_type=ChannelType.TELEGRAM)
        assert binding.address == "555"
        assert binding.is_verified is True

    @pytest.mark.own_replies
    def test_a_missing_bot_token_skips_the_reply_and_still_binds(self, client, member_user, site_settings_override):
        # No response is registered at all, so a request here fails the run.
        site_settings_override(telegram_bot_token=None)
        assert _post(client, _start(_token_for(member_user))).status_code == 204
        assert UserChannelBinding.objects.filter(user=member_user, channel_type=ChannelType.TELEGRAM).exists()

    @pytest.mark.own_replies
    def test_an_unreadable_bot_token_still_lets_the_bind_land(self, client, member_user, site_settings_override):
        # from_site_settings decrypts an encrypted field, so it can raise after the bind has
        # committed — which is why it is resolved inside the try rather than above it.
        class _Unreadable:
            def get_secret_value(self):
                raise RuntimeError("decrypt failed")

        site_settings_override(telegram_bot_token=_Unreadable())
        assert _post(client, _start(_token_for(member_user))).status_code == 204
        assert UserChannelBinding.objects.filter(user=member_user, channel_type=ChannelType.TELEGRAM).exists()


@pytest.mark.usefixtures("telegram_configured")
class TestMyChatMember:
    # "left" is the user deleting the chat, "kicked" is a block. Either way the chat can no
    # longer receive, so both must unbind or every notification burns three retries forever.
    @pytest.mark.parametrize("status", ["kicked", "left"])
    def test_blocking_the_bot_unbinds_immediately(self, client, member_user, status):
        # The disconnect gesture users actually make — nobody types /stop. Handling it here
        # unbinds now rather than at the next delivery's 403.
        bind_chat(member_user, chat_id="555", handle="alice")
        payload = {
            "update_id": 3,
            "my_chat_member": {"chat": {"id": 555, "type": "private"}, "new_chat_member": {"status": status}},
        }
        assert _post(client, payload).status_code == 204
        assert not UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()

    def test_an_unblock_transition_leaves_the_binding_alone(self, client, member_user):
        bind_chat(member_user, chat_id="555", handle="alice")
        payload = {
            "update_id": 4,
            "my_chat_member": {"chat": {"id": 555, "type": "private"}, "new_chat_member": {"status": "member"}},
        }
        assert _post(client, payload).status_code == 204
        assert UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()


@pytest.mark.usefixtures("telegram_configured")
class TestParsingDiscipline:
    def test_an_unmodelled_update_shape_is_a_silent_204_never_a_422(self, client):
        # A 422 is the retry-storm-then-auto-disable path.
        assert _post(client, {"update_id": 5, "poll_answer": {"poll_id": "p"}}).status_code == 204

    def test_a_malformed_body_is_a_silent_204(self, client):
        response = client.post(
            URL, data=b"not json", content_type="application/json", headers={SECRET_HEADER: "s3cret"}
        )
        assert response.status_code == 204

    def test_an_unknown_command_is_a_silent_204(self, client):
        payload = {"update_id": 6, "message": {"chat": {"id": 555, "type": "private"}, "text": "/wat"}}
        assert _post(client, payload).status_code == 204

    def test_plain_text_is_a_silent_204(self, client):
        payload = {"update_id": 7, "message": {"chat": {"id": 555, "type": "private"}, "text": "hello"}}
        assert _post(client, payload).status_code == 204

    def test_a_message_without_a_chat_id_is_a_silent_204(self, client):
        payload = {"update_id": 8, "message": {"message_id": 1, "text": "/start x"}}
        assert _post(client, payload).status_code == 204

    @pytest.mark.parametrize("token", ["A", "AAAAA"])
    def test_a_token_whose_length_breaks_base64_padding_is_a_204_not_a_500(self, client, token):
        # urlsafe_b64decode discards non-alphabet junk, so "!!!!" decodes fine; only a length
        # of 1 mod 4 raises. A user can type this straight into the bot chat.
        assert _post(client, _start(token)).status_code == 204


@pytest.mark.usefixtures("telegram_configured")
class TestNothingEscapesAsA500:
    """The route documents "401 for a bad secret; 2xx for everything else" — enforced, not hoped.

    Telegram retries a non-2xx and eventually disables a webhook that keeps failing, so a DB
    blip or an unreadable credential must not become a 500.
    """

    def test_a_failure_inside_dispatch_answers_204_and_logs_at_error(self, client, member_user, caplog, monkeypatch):
        from django.db import OperationalError

        monkeypatch.setattr(
            "notifications.api.telegram_handlers.binding_state_for_pk",
            lambda pk: (_ for _ in ()).throw(OperationalError("database is locked")),
        )
        with caplog.at_level("DEBUG", logger="daiv.notifications"):
            assert _post(client, _start(_token_for(member_user))).status_code == 204
        records = [r for r in caplog.records if "keep the webhook alive" in r.getMessage()]
        assert [r.levelname for r in records] == ["ERROR"]
        assert all(r.exc_info for r in records), "a swallowed failure must still carry a traceback"

    def test_an_unreadable_stored_secret_is_401_not_a_500(self, client, member_user, caplog, monkeypatch):
        # EncryptedFieldDescriptor raises DecryptionError after a DAIV_ENCRYPTION_KEY rotation,
        # and the read sits ahead of every other guard in the route.
        from core.encryption import DecryptionError

        class _Unreadable:
            @property
            def telegram_webhook_secret(self):
                raise DecryptionError("key rotated")

        token = _token_for(member_user)
        monkeypatch.setattr("notifications.api.views.site_settings", _Unreadable())
        with caplog.at_level("DEBUG", logger="daiv.notifications"):
            assert _post(client, _start(token)).status_code == 401
        records = [r for r in caplog.records if "could not be read" in r.getMessage()]
        assert [r.levelname for r in records] == ["ERROR"]
        assert all(r.exc_info for r in records)


class TestDisabledChannel:
    def test_a_disabled_channel_answers_2xx_without_binding(self, client, member_user, site_settings_override):
        # A failed deleteWebhook must not leave a live binding surface.
        site_settings_override(telegram_enabled=False, telegram_webhook_secret=SecretStr("s3cret"))
        assert _post(client, _start(_token_for(member_user))).status_code == 204
        assert not UserChannelBinding.objects.filter(channel_type=ChannelType.TELEGRAM).exists()


PT = {
    "Connected. DAIV will send your notifications here.": "Ligado.",
    "Disconnected. DAIV will stop sending notifications here.": "Desligado.",
    "This chat is not connected to a DAIV account.": "Esta conversa não está ligada.",
    "Open your DAIV notification channels page and select Connect to link this chat.": "Abra a página.",
    "Message me directly — DAIV notifications are per-account and cannot go to a group.": "Fale comigo em privado.",
}


@pytest.mark.usefixtures("telegram_configured")
class TestReplyLanguage:
    """The bot answers a chat in the language of the account bound to it, else in the instance default."""

    def _reply_to(self, client, payload, httpx_mock) -> str:
        with catalog(PT, code="pt"):
            assert _post(client, payload).status_code == 204
        return _last_reply(httpx_mock)["text"]

    def test_a_portuguese_readers_start_is_confirmed_in_portuguese(self, client, member_user, httpx_mock):
        choose_language(member_user, "pt")

        assert self._reply_to(client, _start(_token_for(member_user)), httpx_mock) == "Ligado."

    def test_a_stop_in_a_chat_bound_to_a_portuguese_reader_is_answered_in_portuguese(
        self, client, member_user, httpx_mock
    ):
        choose_language(member_user, "pt")
        bind_chat(member_user, chat_id="555", handle="alice")

        assert self._reply_to(client, _stop(), httpx_mock) == "Desligado."

    def test_a_chat_bound_to_an_english_reader_is_answered_in_english_whatever_the_default(
        self, client, member_user, httpx_mock, portuguese_default
    ):
        choose_language(member_user, "en")
        bind_chat(member_user, chat_id="555", handle="alice")

        assert self._reply_to(client, _start(""), httpx_mock) == str(MSG_BARE_START)

    @pytest.mark.parametrize(
        ("payload", "reply"),
        [
            (_start(""), "Abra a página."),
            (_stop(chat_id=999), "Esta conversa não está ligada."),
            (_start("x", chat_id=-1001234, chat_type="supergroup"), "Fale comigo em privado."),
        ],
        ids=["bare-start", "stop", "group"],
    )
    def test_an_unbound_or_group_chat_is_answered_in_the_instance_default(
        self, client, httpx_mock, portuguese_default, payload, reply
    ):
        assert self._reply_to(client, payload, httpx_mock) == reply
