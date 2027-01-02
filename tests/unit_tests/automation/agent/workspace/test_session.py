import asyncio
import io
import os
import subprocess  # noqa: S404
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import httpx
import pytest
from sandbox_envs.spec import SandboxSpec
from skills.bundle import SkillBundle
from skills.catalog import SkillCatalog

from automation.agent.setup_progress import SetupProgress, SetupStep
from automation.agent.workspace.session import (
    _CLEAR_SKILLS_COMMAND,
    SandboxAcquisition,
    SandboxSession,
    SessionSeed,
    _make_repo_archive,
    _make_repos_archive,
    acquire_sandbox,
)
from codebase.clients.base import GitEgressCredential
from core.sandbox.capabilities import SandboxCapabilityProbe, SandboxStatus
from core.sandbox.client import SandboxCapabilityError
from core.sandbox.egress import PLATFORM_EGRESS_SECRET_NAME, with_platform_credentials
from core.sandbox.schemas import (
    EgressConfigRequest,
    EgressPolicy,
    EgressRule,
    EgressSecret,
    SandboxCapabilities,
    SandboxVersion,
    StartSessionRequest,
)
from tests.unit_tests.conftest import (
    FakeSandboxClient,
    acquired_session,
    disabled_catalog,
    folder_catalog,
    sandbox_spec,
    write_skill,
)


def _ctx(**attrs) -> Mock:
    """A run's context stub for ``acquire_sandbox``: ``g/app`` on ``main``, with any ``extra_repos``."""
    main = Mock(repo_id="g/app", ref="main")
    attrs = {"extra_repos": (), "skills": SkillCatalog(), "plugins": (), "repo": main} | attrs
    ctx = Mock(repos=(attrs["repo"], *attrs["extra_repos"]), **attrs)
    ctx.adownload_deferred_lfs = attrs.get("adownload_deferred_lfs") or AsyncMock(return_value=ctx)
    return ctx


def _steps(progress: SetupProgress) -> list[tuple[str, str]]:
    return [(step["id"], step["state"]) for step in progress.as_dict()["steps"]]


def _repo_archive() -> bytes:
    data = b"hello\n"
    info = tarfile.TarInfo("README.md")
    info.size = len(data)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _seed() -> AsyncMock:
    return AsyncMock(return_value=SessionSeed(_repo_archive()))


def _credential(token: str | None, *, host: str = "github.com") -> GitEgressCredential:
    return GitEgressCredential.for_token(host=host, token=token)


def _session(
    client, spec: SandboxSpec | None = None, *, credential: GitEgressCredential | None = None
) -> SandboxSession:
    return SandboxSession(
        client, spec or sandbox_spec(), credential_source=AsyncMock(return_value=[credential] if credential else [])
    )


def _injected(egress: EgressConfigRequest) -> list[str]:
    return [secret.value.get_secret_value() for secret in egress.secrets.values()]


async def _started_request(
    spec: SandboxSpec, credential: GitEgressCredential | None, *, client: FakeSandboxClient | None = None
) -> StartSessionRequest:
    """The request a fresh container is started with, for ``spec`` and the credential the run mints."""
    client = client or FakeSandboxClient.opened()
    session = _session(client, spec, credential=credential)
    await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())
    return client.sessions[session.session_id].request


async def _registries_egress(client: FakeSandboxClient) -> EgressConfigRequest:
    """What a fresh container gets on ``client`` from an environment with nothing but the registries on."""
    spec = sandbox_spec(egress=EgressConfigRequest(), package_registries=True)
    return (await _started_request(spec, None, client=client)).egress


def test_a_disabled_spec_has_no_session():
    with pytest.raises(ValueError, match="base image"):
        SandboxSession(FakeSandboxClient.opened(), sandbox_spec(base_image=None))


class TestAcquire:
    async def test_a_fresh_container_starts_from_the_spec(self):
        spec = SandboxSpec(
            base_image="alpine:test",
            memory_bytes=1_234,
            cpus=2.5,
            env_vars={"X": "y"},
            egress=EgressConfigRequest(policy=EgressPolicy(default="allow")),
        )

        request = await _started_request(spec, None)

        assert (request.base_image, request.memory_bytes, request.cpus, request.environment) == (
            "alpine:test",
            1_234,
            2.5,
            {"X": "y"},
        )
        assert request.egress == spec.egress

    @pytest.mark.parametrize("token", [pytest.param("tok", id="push-token"), pytest.param(None, id="token-less")])
    async def test_a_network_off_env_reaches_the_git_host_only_for_a_push_token(self, token):
        """B9: DAIV pushes from the sandbox, so a push token opens a network-off env to the git host alone; a
        token-less run (evals) stays isolated."""
        credential = _credential(token)

        egress = (await _started_request(sandbox_spec(), credential)).egress

        if token:
            [rule] = egress.policy.rules
            assert (egress.policy.default, rule.host) == ("deny", "github.com")
            assert egress.secrets == {rule.inject: EgressSecret(header=credential.header, value=credential.value)}
        else:
            assert egress is None

    async def test_a_network_off_env_stays_isolated_without_a_credential(self):
        """B9: no derivable credential (a clone URL without a host) leaves a network-off env with no network."""
        assert (await _started_request(sandbox_spec(), None)).egress is None

    @pytest.mark.parametrize(
        ("credential", "hosts"),
        [
            pytest.param(None, ["api.example.com"], id="no-credential"),
            pytest.param(GitEgressCredential(host="github.com"), ["github.com", "api.example.com"], id="token-less"),
        ],
    )
    async def test_a_network_on_env_keeps_its_rules_without_a_push_token(self, credential, hosts):
        """Without a push token a network-on env keeps its rules, behind the git host when a credential names one."""
        spec = sandbox_spec(egress=EgressConfigRequest(policy=EgressPolicy(rules=[EgressRule(host="api.example.com")])))

        egress = (await _started_request(spec, credential)).egress

        assert [rule.host for rule in egress.policy.rules] == hosts
        assert PLATFORM_EGRESS_SECRET_NAME not in egress.secrets

    async def test_a_network_on_env_gets_the_git_host_first_with_the_push_token(self):
        spec = sandbox_spec(egress=EgressConfigRequest(policy=EgressPolicy(rules=[EgressRule(host="api.example.com")])))
        credential = _credential("tok")

        egress = (await _started_request(spec, credential)).egress

        assert [(rule.host, rule.inject) for rule in egress.policy.rules] == [
            ("github.com", PLATFORM_EGRESS_SECRET_NAME),
            ("api.example.com", None),
        ]
        assert _injected(egress) == [credential.value.get_secret_value()]

    @pytest.mark.parametrize("token", [pytest.param("tok", id="push-token"), pytest.param(None, id="token-less")])
    async def test_the_package_registries_follow_the_environments_rules(self, token):
        spec = sandbox_spec(
            egress=EgressConfigRequest(policy=EgressPolicy(rules=[EgressRule(host="api.example.com")])),
            package_registries=True,
        )

        hosts = [rule.host for rule in (await _started_request(spec, _credential(token))).egress.policy.rules]

        assert hosts[:2] == ["github.com", "api.example.com"]
        assert {"pypi.org"} <= set(hosts[2:])

    @pytest.mark.parametrize(("version", "by_path"), [("v1.0.0", True), ("0.6.1", False)])
    async def test_the_registries_path_rules_reach_only_a_sandbox_that_enforces_them(self, version, by_path):
        client = FakeSandboxClient.opened()
        client.version = SandboxVersion(version=version)

        egress = await _registries_egress(client)

        assert any(rule.path_prefix for rule in egress.policy.rules) is by_path
        assert {"registry.npmjs.org"} <= {rule.host for rule in egress.policy.rules}

    async def test_the_registries_path_rules_stay_out_when_the_sandbox_does_not_say_what_it_is(self):
        client = FakeSandboxClient.opened()
        client.fail("get_capabilities")

        egress = await _registries_egress(client)

        assert egress.policy.rules
        assert not any(rule.path_prefix for rule in egress.policy.rules)

    async def test_the_package_registries_never_open_a_network_off_env(self):
        """An unusable egress config fails closed to no network, and the stored switch must not reopen it."""
        assert (await _started_request(sandbox_spec(package_registries=True), None)).egress is None

    async def test_turning_the_package_registries_on_reaches_a_warm_container(self):
        """The switch is no environment change: the next turn keeps the container and pushes the new rules onto it."""
        client = FakeSandboxClient.opened()
        policy = EgressConfigRequest(policy=EgressPolicy(rules=[EgressRule(host="api.example.com")]))
        before = sandbox_spec(egress=policy)
        session_id = await _running(client, policy)

        session = _session(client, sandbox_spec(egress=policy, package_registries=True), credential=None)
        await session.acquire(prior_id=session_id, prior_fingerprint=before.fingerprint, seed=_seed())

        assert session.session_id == session_id
        assert {"pypi.org"} <= {rule.host for rule in client.sessions[session_id].egress.policy.rules}

    async def test_a_new_token_is_not_an_environment_change(self):
        """A GitHub installation token is minted for every run, and the fingerprint covers the policy, never the
        secret: the next turn reuses the container and pushes the new token onto it."""
        client = FakeSandboxClient.opened()
        spec = sandbox_spec()
        first = _session(client, spec, credential=_credential("tok-1"))
        await first.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())
        session_id = first.session_id
        first.mark_checkpointed()
        await first.release(resumable=True)

        fresh = _credential("tok-2")
        second = _session(client, spec, credential=fresh)
        await second.acquire(
            prior_id=session_id, prior_fingerprint=spec.fingerprint, prior_person=first.person, seed=_seed()
        )

        assert second.session_id == session_id
        assert client.method_names()[-3:] == ["session_exists", "update_egress", "run_commands"]
        assert _injected(client.sessions[session_id].egress) == [fresh.value.get_secret_value()]

    async def test_acquiring_twice_is_refused(self):
        client = FakeSandboxClient.opened()
        session = _session(client)
        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        with pytest.raises(RuntimeError, match="already acquired"):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

    @pytest.mark.parametrize("failure", [asyncio.CancelledError(), RuntimeError("clone failed")], ids=["stop", "error"])
    async def test_a_seed_whose_archives_fail_to_build_starts_no_container(self, failure):
        client = FakeSandboxClient.opened()
        session = _session(client)

        with pytest.raises(type(failure)):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=AsyncMock(side_effect=failure))

        assert client.calls_to("start_session") == []
        assert not session.is_acquired

    async def test_a_cancelled_seed_removes_the_new_container(self, caplog):
        client = FakeSandboxClient.opened()
        _cancel_after(client, "seed_session")
        session = _session(client)

        with caplog.at_level("ERROR", logger="daiv.tools"), pytest.raises(asyncio.CancelledError):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert client.calls_to("close_session") == [("sess-1", True)]
        assert client.sessions == {}
        assert not session.is_acquired
        assert not caplog.records

    @pytest.mark.parametrize("method", ["session_exists", "update_egress"])
    async def test_a_cancelled_warm_reuse_stops_the_prior_container(self, method, caplog):
        """A chat Stop mid-reuse leaves the warm container the probe restarted unheld, where ``release`` cannot stop
        it: acquire stops it, keeping it for the thread's next turn, and does not log the cancellation as a failure."""
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, _started_egress("turn-start"))
        client.sessions[prior_id].state = "stopped"
        session = _session(client, credential=_credential("fresh", host="gitlab.com"))
        _cancel_after(client, method)

        with caplog.at_level("ERROR", logger="daiv.tools"), pytest.raises(asyncio.CancelledError):
            await session.acquire(prior_id=prior_id, prior_fingerprint=sandbox_spec().fingerprint, seed=_seed())

        assert client.calls_to("close_session") == [(prior_id, False)]
        assert client.sessions[prior_id].state == "stopped"
        assert not session.is_acquired
        assert not caplog.records

    @pytest.mark.parametrize(
        "error", [httpx.ConnectError("refused"), RuntimeError("close bug")], ids=["transport", "bug"]
    )
    async def test_a_failed_stop_after_a_cancelled_reuse_is_logged_under_the_cancellation(self, error, caplog):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, _started_egress("turn-start"))
        session = _session(client, credential=_credential("fresh", host="gitlab.com"))
        _cancel_after(client, "session_exists")
        client.close_session = AsyncMock(side_effect=error)

        with caplog.at_level("WARNING", logger="daiv.tools"), pytest.raises(asyncio.CancelledError):
            await session.acquire(prior_id=prior_id, prior_fingerprint=None, seed=_seed())

        assert [record.levelname for record in caplog.records] == ["ERROR"]
        assert "may have leaked" in caplog.text

    async def test_a_failed_warm_reuse_stops_the_prior_container(self):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, _started_egress("turn-start"))
        client.sessions[prior_id].state = "stopped"
        client.update_egress = AsyncMock(side_effect=ValueError("unserializable egress"))
        session = _session(client, credential=_credential("fresh", host="gitlab.com"))

        with pytest.raises(ValueError, match="unserializable"):
            await session.acquire(prior_id=prior_id, prior_fingerprint=None, seed=_seed())

        assert client.calls_to("close_session") == [(prior_id, False)]
        assert client.sessions[prior_id].state == "stopped"

    async def test_an_environment_change_removes_the_warm_container_without_waking_it(self):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, None)
        client.sessions[prior_id].state = "stopped"
        session = _session(client, sandbox_spec(base_image="python:3.13"))

        await session.acquire(prior_id=prior_id, prior_fingerprint=sandbox_spec().fingerprint, seed=_seed())
        session_id = session.session_id

        assert client.calls_to("session_exists") == []
        assert client.calls_to("close_session") == [(prior_id, True)]
        assert prior_id not in client.sessions
        assert session_id != prior_id
        assert session.acquisition is SandboxAcquisition.ENV_CHANGED

    async def test_another_set_of_fetched_submodules_replaces_the_warm_container(self):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, None)
        earlier = SandboxSession(client, sandbox_spec(), fetched_submodules=("g/app:libs/core=g/core",))
        session = SandboxSession(client, sandbox_spec())

        await session.acquire(prior_id=prior_id, prior_fingerprint=earlier.fingerprint, seed=_seed())

        assert prior_id not in client.sessions
        assert session.session_id != prior_id
        assert session.acquisition is SandboxAcquisition.ENV_CHANGED

    async def test_the_same_fetched_submodules_reuse_the_warm_container(self):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, None)
        fetched = ("g/app:libs/core=g/core",)
        earlier = SandboxSession(client, sandbox_spec(), fetched_submodules=fetched)
        session = SandboxSession(client, sandbox_spec(), fetched_submodules=fetched)

        await session.acquire(prior_id=prior_id, prior_fingerprint=earlier.fingerprint, seed=_seed())

        assert session.session_id == prior_id
        assert session.acquisition is SandboxAcquisition.WARM

    def test_with_no_fetched_submodules_the_fingerprint_is_the_specs(self):
        assert SandboxSession(FakeSandboxClient.opened(), sandbox_spec()).fingerprint == sandbox_spec().fingerprint

    @pytest.mark.parametrize("browser", [True, False], ids=["turned-on", "turned-off"])
    async def test_turning_the_browser_on_or_off_reuses_the_warm_container(self, browser):
        """FR-017a: the Browser field is outside the fingerprint, so the next run keeps the session's sandbox."""
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, None)
        session = _session(client, sandbox_spec(browser=browser))

        await session.acquire(
            prior_id=prior_id, prior_fingerprint=sandbox_spec(browser=not browser).fingerprint, seed=_seed()
        )

        assert session.session_id == prior_id
        assert session.acquisition is SandboxAcquisition.WARM
        assert client.calls_to("close_session") == []

    @pytest.mark.parametrize("stops", [1, 2])
    async def test_a_start_cancelled_in_flight_removes_the_container_it_still_creates(self, stops):
        client = FakeSandboxClient.opened()
        in_flight = _in_flight(client, "start_session", acts_first=True)
        session = _session(client)

        task = asyncio.create_task(session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed()))
        await _stop_in_flight(task, *in_flight, stops=stops)

        assert client.calls_to("close_session") == [("sess-1", True)]
        assert client.sessions == {}
        assert not session.is_acquired

    @pytest.mark.parametrize(
        ("answer", "leak_logged"),
        [
            pytest.param(httpx.ReadTimeout("no answer"), True, id="no-answer"),
            pytest.param(httpx.ConnectError("refused"), False, id="never-sent"),
            pytest.param(httpx.HTTPStatusError("500", request=None, response=httpx.Response(500)), False, id="refused"),
        ],
    )
    async def test_a_cancelled_start_that_then_fails_is_still_a_cancellation(self, answer, leak_logged, caplog):
        client = FakeSandboxClient.opened()
        client.start_session = AsyncMock(side_effect=answer)
        in_flight = _in_flight(client, "start_session")
        task = asyncio.create_task(_session(client).acquire(prior_id=None, prior_fingerprint=None, seed=_seed()))

        with caplog.at_level("ERROR", logger="daiv.tools"):
            await _stop_in_flight(task, *in_flight, stops=1)

        assert ("may have leaked" in caplog.text) is leak_logged

    async def test_a_reaped_container_of_a_changed_environment_is_replaced_quietly(self, caplog):
        client = FakeSandboxClient.opened()
        client.fail("close_session", status=404)
        session = _session(client, sandbox_spec(base_image="python:3.13"))

        with caplog.at_level("WARNING", logger="daiv.tools"):
            await session.acquire(prior_id="sess-gone", prior_fingerprint=sandbox_spec().fingerprint, seed=_seed())

        assert session.is_acquired
        assert not caplog.records

    async def test_a_repeated_stop_still_removes_a_cancelled_seeds_container(self):
        client = FakeSandboxClient.opened()
        in_flight = _in_flight(client, "close_session")
        session = _session(client)

        _cancel_after(client, "seed_session")

        task = asyncio.create_task(session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed()))
        await _stop_in_flight(task, *in_flight, stops=1)

        assert client.sessions == {}

    async def test_a_repeated_stop_still_stops_a_cancelled_reuses_container(self):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, _started_egress("turn-start"))
        session = _session(client, credential=_credential("fresh", host="gitlab.com"))
        _cancel_after(client, "session_exists")
        in_flight = _in_flight(client, "close_session")

        task = asyncio.create_task(session.acquire(prior_id=prior_id, prior_fingerprint=None, seed=_seed()))
        await _stop_in_flight(task, *in_flight, stops=1)

        assert client.sessions[prior_id].state == "stopped"


class TestDocker:
    @staticmethod
    def _client(*, supported: bool) -> FakeSandboxClient:
        client = FakeSandboxClient.opened()
        client.capabilities = SandboxCapabilities(docker=supported)
        return client

    @staticmethod
    def _errors(caplog) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == "daiv.tools" and r.levelname == "ERROR"]

    async def test_a_spec_with_docker_starts_a_container_with_docker(self):
        client = self._client(supported=True)
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert client.sessions[session.session_id].request.docker is True
        assert session.spec.docker is True

    async def test_a_spec_without_docker_neither_asks_for_it_nor_asks_the_service(self):
        client = self._client(supported=True)
        session = _session(client)

        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert client.sessions[session.session_id].request.docker is False
        assert client.calls_to("get_capabilities") == []

    async def test_a_service_without_docker_runs_the_session_without_it_and_logs_why(self, caplog):
        client = self._client(supported=False)
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        [(request,)] = client.calls_to("start_session")
        assert request.docker is False
        assert session.spec.docker is False
        assert session.fingerprint == sandbox_spec().fingerprint
        [error] = self._errors(caplog)
        assert "does not support it" in error

    async def test_a_start_refused_for_docker_is_retried_without_it(self, caplog):
        """The cached answer is stale, so only the start finds out."""
        client = self._client(supported=False)
        session = _session(client, sandbox_spec(docker=True))

        with patch.object(SandboxCapabilityProbe, "aget", AsyncMock(return_value=SandboxStatus(docker=True))):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert [request.docker for (request,) in client.calls_to("start_session")] == [True, False]
        assert session.is_acquired
        assert session.spec.docker is False
        [error] = self._errors(caplog)
        assert "does not support it" in error

    async def test_a_new_container_does_not_ask_for_docker_while_the_service_gives_no_answer(self, caplog):
        """A service older than Docker ignores the field, so its start would not tell that there is no engine."""
        client = self._client(supported=True)
        client.fail("get_capabilities", status=None)
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        [(request,)] = client.calls_to("start_session")
        assert request.docker is False
        assert session.fingerprint == sandbox_spec().fingerprint
        [error] = self._errors(caplog)
        assert "could not be asked" in error

    @pytest.mark.parametrize("status", [500, 503])
    async def test_an_engine_that_does_not_start_leaves_the_run_without_docker(self, caplog, status):
        client = self._client(supported=True)
        start = client.start_session

        async def start_without_engine(request: StartSessionRequest) -> str:
            session_id = await start(request)
            if request.docker:
                raise client._status_error("start_session", status, "Sandbox could not be started")
            return session_id

        session = _session(client, sandbox_spec(docker=True))
        with patch.object(client, "start_session", start_without_engine):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert [request.docker for (request,) in client.calls_to("start_session")] == [True, False]
        assert session.is_acquired
        assert session.spec.docker is False
        [error] = self._errors(caplog)
        assert str(status) in error

    async def test_a_service_that_starts_no_sandbox_at_all_fails_the_run(self):
        client = self._client(supported=True)
        client.fail("start_session", status=503, detail="Sandbox could not be started")
        session = _session(client, sandbox_spec(docker=True))

        with pytest.raises(httpx.HTTPStatusError):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert [request.docker for (request,) in client.calls_to("start_session")] == [True, False]

    async def test_another_refused_start_is_not_retried(self):
        client = self._client(supported=True)
        client.fail("start_session", status=400, detail="base_image is not a valid image reference")
        session = _session(client, sandbox_spec(docker=True))

        with pytest.raises(httpx.HTTPStatusError):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert len(client.calls_to("start_session")) == 1

    @pytest.mark.parametrize("docker", [True, False], ids=["turned-on", "turned-off"])
    async def test_turning_docker_on_or_off_replaces_the_warm_container(self, docker):
        client = self._client(supported=True)
        prior_id = await _running(client, None)
        session = _session(client, sandbox_spec(docker=docker))

        await session.acquire(
            prior_id=prior_id, prior_fingerprint=sandbox_spec(docker=not docker).fingerprint, seed=_seed()
        )

        assert prior_id not in client.sessions
        assert session.acquisition is SandboxAcquisition.ENV_CHANGED

    @pytest.mark.parametrize("answers", [True, False], ids=["supported", "no-answer"])
    async def test_a_warm_container_with_docker_is_reused(self, answers):
        client = self._client(supported=True)
        if not answers:
            client.fail("get_capabilities", status=None)
        prior_id = await _running(client, None)
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(prior_id=prior_id, prior_fingerprint=sandbox_spec(docker=True).fingerprint, seed=_seed())

        assert (session.session_id, session.acquisition) == (prior_id, SandboxAcquisition.WARM)
        assert session.spec.docker is True

    @pytest.mark.parametrize("prior_hook_plugins", [(), (1,)], ids=["gone", "plugin-removed"])
    async def test_the_successor_of_a_container_with_docker_does_not_ask_for_it_without_an_answer(
        self, caplog, prior_hook_plugins
    ):
        client = self._client(supported=True)
        client.fail("get_capabilities", status=None)
        prior_id = await _running(client, None)
        if not prior_hook_plugins:
            del client.sessions[prior_id]
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(
            prior_id=prior_id,
            prior_fingerprint=sandbox_spec(docker=True).fingerprint,
            seed=_seed(),
            prior_hook_plugins=prior_hook_plugins,
        )

        assert client.sessions[session.session_id].request.docker is False
        assert session.spec.docker is False
        [error] = self._errors(caplog)
        assert "could not be asked" in error

    async def test_a_warm_container_with_docker_is_replaced_once_the_service_has_none(self, caplog):
        """The service no longer starts its engine, so the agent must not be told it has one."""
        client = self._client(supported=False)
        prior_id = await _running(client, None)
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(prior_id=prior_id, prior_fingerprint=sandbox_spec(docker=True).fingerprint, seed=_seed())

        assert prior_id not in client.sessions
        assert session.acquisition is SandboxAcquisition.ENV_CHANGED
        assert session.spec.docker is False
        assert len(self._errors(caplog)) == 1

    async def test_a_warm_container_of_a_checkpoint_without_a_fingerprint_is_replaced_for_docker(self):
        client = self._client(supported=True)
        prior_id = await _running(client, None)
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(prior_id=prior_id, prior_fingerprint=None, seed=_seed())

        assert prior_id not in client.sessions
        assert client.sessions[session.session_id].request.docker is True

    async def test_a_warm_container_that_had_to_go_without_docker_is_reused_while_the_service_has_none(self):
        client = self._client(supported=False)
        prior_id = await _running(client, None)
        session = _session(client, sandbox_spec(docker=True))

        await session.acquire(prior_id=prior_id, prior_fingerprint=sandbox_spec().fingerprint, seed=_seed())

        assert (session.session_id, session.acquisition) == (prior_id, SandboxAcquisition.WARM)
        assert session.spec.docker is False


class TestAcquisition:
    async def test_a_fresh_session_has_acquired_nothing(self):
        assert _session(FakeSandboxClient.opened()).acquisition is SandboxAcquisition.NOT_ACQUIRED

    async def test_a_thread_without_a_container_gets_a_new_one(self):
        session = _session(FakeSandboxClient.opened())

        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert session.acquisition is SandboxAcquisition.NEW

    async def test_a_live_warm_container_is_reused(self):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, None)
        session = _session(client)

        await session.acquire(prior_id=prior_id, prior_fingerprint=sandbox_spec().fingerprint, seed=_seed())
        session_id = session.session_id

        assert (session_id, session.acquisition) == (prior_id, SandboxAcquisition.WARM)

    @pytest.mark.parametrize("status", [404, None], ids=["reaped", "unconfirmed"])
    async def test_a_container_that_is_gone_is_replaced(self, status):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, None)
        client.fail("session_exists", status=status)
        session = _session(client)

        await session.acquire(prior_id=prior_id, prior_fingerprint=None, seed=_seed())
        session_id = session.session_id

        assert session_id != prior_id
        assert session.acquisition is SandboxAcquisition.GONE

    async def test_a_container_that_refuses_the_runs_egress_is_replaced(self):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, _started_egress("turn-start"))
        client.fail("update_egress", status=409)
        session = _session(client, credential=_credential("fresh", host="gitlab.com"))

        await session.acquire(prior_id=prior_id, prior_fingerprint=None, seed=_seed())

        assert session.acquisition is SandboxAcquisition.EGRESS_FAILED

    async def test_it_outlives_the_release_for_the_runs_record(self):
        session = _session(FakeSandboxClient.opened())
        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        await session.release(resumable=True)

        assert session.acquisition is SandboxAcquisition.NEW

    async def test_a_failed_acquire_stays_not_acquired(self):
        client = FakeSandboxClient.opened()
        client.fail("start_session", status=500)
        session = _session(client)

        with pytest.raises(httpx.HTTPStatusError):
            await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        assert session.acquisition is SandboxAcquisition.NOT_ACQUIRED


def _cancel_after(client: FakeSandboxClient, method: str) -> None:
    """Make ``method`` take effect and then raise ``CancelledError``, as a chat Stop landing on its request does."""
    call = getattr(client, method)

    async def _cancelled(*args, **kwargs):
        await call(*args, **kwargs)
        raise asyncio.CancelledError

    setattr(client, method, _cancelled)


def _in_flight(
    client: FakeSandboxClient, method: str, *, acts_first: bool = False
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold ``method``'s request in flight until ``gate`` is set, setting ``reached`` once it is held.

    ``acts_first`` has the sandbox act before the response is held, as it finishes a start DAIV stopped waiting for.
    """
    call = getattr(client, method)
    reached, gate = asyncio.Event(), asyncio.Event()

    async def _held(*args, **kwargs):
        result = await call(*args, **kwargs) if acts_first else None
        reached.set()
        await gate.wait()
        return result if acts_first else await call(*args, **kwargs)

    setattr(client, method, _held)
    return reached, gate


async def _stop_in_flight(task: asyncio.Task, reached: asyncio.Event, gate: asyncio.Event, *, stops: int) -> None:
    """Cancel ``task`` ``stops`` times while its request is held, as repeated chat Stops do, then let it answer."""
    await asyncio.wait_for(reached.wait(), timeout=5)
    for _ in range(stops):
        task.cancel("stop")
        await asyncio.sleep(0)
    gate.set()
    with pytest.raises(asyncio.CancelledError, match="stop"):
        await asyncio.wait_for(task, timeout=5)


def _started_egress(token: str | None, env: EgressConfigRequest | None = None) -> EgressConfigRequest:
    credential = _credential(token, host="gitlab.com")
    return with_platform_credentials(env, [credential])


async def _running(client: FakeSandboxClient, egress: EgressConfigRequest | None) -> str:
    return await client.start_session(StartSessionRequest(base_image="python:3.12", egress=egress))


class TestRefreshCredential:
    @pytest.mark.parametrize(
        "started_with",
        [
            pytest.param(None, id="no-egress-proxy"),
            pytest.param(EgressConfigRequest(), id="no-platform-rule"),
            pytest.param(_started_egress(None), id="token-less-start"),
        ],
    )
    async def test_a_session_without_a_platform_token_mints_nothing(self, started_with):
        """B8: a session started with no platform token is never credentialed at publish time."""
        client = FakeSandboxClient.opened()
        source = AsyncMock()
        session = acquired_session(
            client, await _running(client, started_with), egress=started_with, credential_source=source
        )

        assert await session.refresh_credential() is False

        source.assert_not_awaited()
        assert client.calls_to("update_egress") == []

    @pytest.mark.parametrize(
        "remint",
        [
            pytest.param(None, id="no-credential"),
            pytest.param(_credential(None, host="gitlab.com"), id="token-less"),
            pytest.param(_credential("turn-start", host="gitlab.com"), id="same-token"),
        ],
    )
    async def test_a_remint_with_nothing_new_pushes_nothing(self, remint):
        """B8: a re-mint with no token, or the turn-start one (GitLab's day-cached token), pushes nothing."""
        client = FakeSandboxClient.opened()
        started = _started_egress("turn-start")
        source = AsyncMock(return_value=[remint] if remint else [])
        session = acquired_session(client, await _running(client, started), egress=started, credential_source=source)

        assert await session.refresh_credential() is False

        source.assert_awaited_once()
        assert client.calls_to("update_egress") == []

    async def test_a_rotated_token_is_pushed_once(self):
        """B8: a new token reaches the container; a second refresh with the same token pushes nothing."""
        client = FakeSandboxClient.opened()
        started = _started_egress("turn-start")
        fresh = _credential("fresh", host="gitlab.com")
        session_id = await _running(client, started)
        session = acquired_session(
            client, session_id, egress=started, credential_source=AsyncMock(return_value=[fresh])
        )

        assert await session.refresh_credential() is True
        assert await session.refresh_credential() is False

        assert client.calls_to("update_egress") == [(session_id, with_platform_credentials(started, [fresh]))]

    async def test_a_failed_push_raises(self):
        """The publisher logs a failed push and publishes with the turn-start token, so the session raises it."""
        client = FakeSandboxClient.opened()
        started = _started_egress("turn-start")
        session = acquired_session(
            client,
            await _running(client, started),
            egress=started,
            credential_source=AsyncMock(return_value=[_credential("fresh", host="gitlab.com")]),
        )
        client.fail("update_egress", status=500)

        with pytest.raises(httpx.HTTPStatusError):
            await session.refresh_credential()

    async def test_it_needs_an_acquired_session(self):
        with pytest.raises(RuntimeError, match="acquired"):
            await _session(FakeSandboxClient.opened()).refresh_credential()

    @pytest.mark.parametrize("reuse", [pytest.param(False, id="fresh"), pytest.param(True, id="reused")])
    async def test_it_refreshes_the_token_acquire_provisioned(self, reuse):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, _started_egress("turn-start")) if reuse else None
        rotated = _credential("tok-2", host="gitlab.com")
        source = AsyncMock(side_effect=[[_credential("tok-1", host="gitlab.com")], [rotated]])
        session = SandboxSession(client, sandbox_spec(), credential_source=source)
        await session.acquire(prior_id=prior_id, prior_fingerprint=None, seed=_seed())
        session_id = session.session_id

        assert await session.refresh_credential() is True

        assert _injected(client.sessions[session_id].egress) == [rotated.value.get_secret_value()]


class TestRelease:
    async def test_it_is_idempotent(self):
        client = FakeSandboxClient.opened()
        session = acquired_session(client, client.add_running_session("sess-1"))

        await session.release(resumable=True)
        await session.release(resumable=True)

        assert client.calls_to("close_session") == [("sess-1", False)]
        assert not session.is_acquired

    @pytest.mark.parametrize(("status", "leak_logged"), [(404, False), (409, True), (500, True), (None, True)])
    @pytest.mark.parametrize("resumable", [True, False])
    async def test_a_failed_close_is_logged_not_raised(self, status, leak_logged, resumable, caplog):
        client = FakeSandboxClient.opened()
        session = acquired_session(client, client.add_running_session("sess-1"))
        client.fail("close_session", status=status)

        with caplog.at_level("ERROR", logger="daiv.tools"):
            await session.release(resumable=resumable)

        assert client.calls_to("close_session") == [("sess-1", not resumable)]
        assert ("sandbox session sess-1" in caplog.text and "may have leaked" in caplog.text) is leak_logged

    async def test_it_finishes_a_cleanup_a_repeated_stop_abandoned(self):
        client = FakeSandboxClient.opened()
        reached, gate = _in_flight(client, "start_session", acts_first=True)
        session = _session(client)
        node = asyncio.create_task(session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed()))
        await asyncio.wait_for(reached.wait(), timeout=5)
        node.cancel()
        await asyncio.sleep(0)

        release = asyncio.create_task(session.release(resumable=True))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(release, timeout=5)
        client.is_open = False
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(node, timeout=5)

        assert client.sessions == {}

    async def test_a_repeated_stop_does_not_interrupt_the_close(self):
        client = FakeSandboxClient.opened()
        session = acquired_session(client, client.add_running_session("sess-1"))
        in_flight = _in_flight(client, "close_session")

        task = asyncio.create_task(session.release(resumable=True))
        await _stop_in_flight(task, *in_flight, stops=2)

        assert client.sessions["sess-1"].state == "stopped"

    async def test_an_unacquired_session_closes_nothing(self):
        client = FakeSandboxClient.opened()

        await _session(client).release(resumable=False)

        assert client.calls == []


def _tar_members(archive: bytes | None) -> dict[str, bytes]:
    assert archive is not None
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
        return {member.name: member.type for member in tf.getmembers()}


async def test_acquire_sandbox_seeds_a_fresh_session_with_the_repo_and_the_runs_skills(tmp_path: Path):
    repo_dir = tmp_path / "repoX"
    repo_dir.mkdir(parents=True)
    (repo_dir / "README.md").write_text("hello")
    write_skill(tmp_path / "skills", "skill-one", "x")
    client = FakeSandboxClient.opened()
    session = _session(client)
    ctx = _ctx(gitrepo=Mock(working_dir=str(repo_dir)), skills=folder_catalog(tmp_path / "skills"))

    await acquire_sandbox(session, ctx, {})

    seeded = client.sessions[session.session_id]
    assert seeded.repo_files == {"README.md"}
    assert set(seeded.skills) == {"skill-one/SKILL.md"}
    assert seeded.repos_files is None


async def test_a_fresh_container_is_seeded_after_the_deferred_lfs_download(tmp_path: Path):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    client = FakeSandboxClient.opened()
    session = _session(client)
    downloaded = Mock(gitrepo=Mock(working_dir=str(repo_dir)), extra_repos=())

    def download():
        (repo_dir / "big.bin").write_bytes(b"content")
        return downloaded

    ctx = _ctx(adownload_deferred_lfs=AsyncMock(side_effect=download))

    assert await acquire_sandbox(session, ctx, {}) is downloaded
    assert client.sessions[session.session_id].repo_files == {"big.bin"}


async def test_a_warm_container_downloads_no_lfs():
    client = FakeSandboxClient.opened()
    prior_id = await _running(client, None)
    session = _session(client)
    ctx = Mock(adownload_deferred_lfs=AsyncMock(), skills=SkillCatalog(), plugins=())

    checkpointed = {"session_id": prior_id, "sandbox_fingerprint": sandbox_spec().fingerprint}
    assert await acquire_sandbox(session, ctx, checkpointed) is ctx
    assert session.acquisition is SandboxAcquisition.WARM
    ctx.adownload_deferred_lfs.assert_not_awaited()


async def test_reusing_a_warm_container_never_takes_the_worker_clone():
    client = FakeSandboxClient.opened()
    prior_id = await _running(client, None)
    session = _session(client)
    ctx = Mock(extra_repos=(), skills=SkillCatalog(), plugins=())
    type(ctx).gitrepo = PropertyMock(side_effect=AssertionError("a warm container needs no clone"))

    await acquire_sandbox(session, ctx, {"session_id": prior_id, "sandbox_fingerprint": sandbox_spec().fingerprint})

    assert (session.session_id, session.acquisition) == (prior_id, SandboxAcquisition.WARM)


class TestSetupSteps:
    async def _acquire(self, client, tmp_path: Path, checkpointed: dict, **ctx) -> SetupProgress:
        progress = SetupProgress()
        session = SandboxSession(client, sandbox_spec(name="Python"), progress=progress)
        await progress.plan({SetupStep.WAKE: {}, SetupStep.UPDATE: {}} if checkpointed else {})
        await acquire_sandbox(session, _ctx(gitrepo=Mock(working_dir=str(tmp_path)), **ctx), checkpointed)
        return progress

    async def test_a_new_sandbox_is_cloned_for_started_and_seeded(self, tmp_path):
        extra = (_extra_handle("g/sub/mod", tmp_path),)
        progress = await self._acquire(FakeSandboxClient.opened(), tmp_path, {}, extra_repos=extra)

        clone, start, copy = progress.as_dict()["steps"]
        assert (clone["id"], clone["state"], clone["repos"], clone["ref"]) == ("clone", "done", ["app", "mod"], "main")
        assert (start["id"], start["state"], start["env"]) == ("start", "done", "Python")
        assert (copy["id"], copy["state"]) == ("copy", "done")

    async def test_a_reused_sandbox_is_only_woken(self, tmp_path):
        client = FakeSandboxClient.opened()
        checkpointed = {"session_id": await _running(client, None), "sandbox_fingerprint": sandbox_spec().fingerprint}

        assert _steps(await self._acquire(client, tmp_path, checkpointed)) == [("wake", "done"), ("update", "pending")]

    async def test_a_sandbox_where_a_missing_plugins_hooks_may_have_run_says_so(self, tmp_path):
        client = FakeSandboxClient.opened()
        session_id = await _running(client, None)
        checkpointed = {"session_id": session_id, "sandbox_hook_plugins": [1]}

        progress = await self._acquire(client, tmp_path, checkpointed)

        assert progress.as_dict()["steps"][0]["reason"] == "plugin_gone"
        assert session_id not in client.sessions

    @pytest.mark.parametrize(
        ("gone", "reason"), [pytest.param(True, "gone", id="gone"), pytest.param(False, "env_changed", id="changed")]
    )
    async def test_a_sandbox_that_cannot_be_reused_says_why_and_a_new_one_is_prepared(self, tmp_path, gone, reason):
        client = FakeSandboxClient.opened()
        prior_id = "missing" if gone else await _running(client, None)
        fingerprint = sandbox_spec().fingerprint if gone else "another"

        progress = await self._acquire(client, tmp_path, {"session_id": prior_id, "sandbox_fingerprint": fingerprint})

        assert _steps(progress) == [("wake", "skipped"), ("clone", "done"), ("start", "done"), ("copy", "done")]
        assert progress.as_dict()["steps"][0]["reason"] == reason

    @pytest.mark.parametrize(
        ("reported", "granted", "state"),
        [
            pytest.param(True, True, "done", id="with-docker"),
            pytest.param(False, False, "gap", id="unsupported"),
            pytest.param(True, False, "gap", id="refused-at-the-start"),
        ],
    )
    async def test_a_sandbox_that_starts_without_the_docker_it_asked_for_is_a_gap(
        self, tmp_path, reported, granted, state
    ):
        client = FakeSandboxClient.opened()
        client.capabilities = SandboxCapabilities(docker=granted)
        progress = SetupProgress()
        session = SandboxSession(client, sandbox_spec(docker=True), progress=progress)

        with patch.object(SandboxCapabilityProbe, "aget", AsyncMock(return_value=SandboxStatus(docker=reported))):
            await acquire_sandbox(session, _ctx(gitrepo=Mock(working_dir=str(tmp_path))), {})

        assert _steps(progress) == [("clone", "done"), ("start", state), ("copy", "done")]

    async def test_a_container_that_does_not_start_fails_that_step_alone(self, tmp_path):
        client = FakeSandboxClient.opened()
        client.start_session = AsyncMock(side_effect=RuntimeError("no image"))
        progress = SetupProgress()
        session = SandboxSession(client, sandbox_spec(), progress=progress)

        with pytest.raises(RuntimeError, match="no image"):
            await acquire_sandbox(session, _ctx(gitrepo=Mock(working_dir=str(tmp_path))), {})

        assert _steps(progress) == [("clone", "done"), ("start", "failed"), ("copy", "pending")]


class TestSkills:
    """Every acquired container holds the run's skills and nothing else in ``/workspace/skills``."""

    def _bundle(self, root: Path, **skills: str) -> SkillBundle:
        for name, description in skills.items():
            write_skill(root, name, description)
        root.mkdir(exist_ok=True)
        return SkillBundle(folder_catalog(root))

    async def _acquire(self, client, bundle: SkillBundle, prior_id: str | None) -> SandboxSession:
        session = _session(client)
        await session.acquire(
            prior_id=prior_id, prior_fingerprint=sandbox_spec().fingerprint, seed=_seed(), skills=bundle
        )
        return session

    async def test_a_reused_container_holds_only_the_new_runs_skills(self, tmp_path):
        client = FakeSandboxClient.opened()
        first = await self._acquire(client, self._bundle(tmp_path / "one", kept="first", deleted="x"), None)
        held = client.sessions[first.session_id]

        second = await self._acquire(client, self._bundle(tmp_path / "two", kept="second"), first.session_id)

        assert second.acquisition is SandboxAcquisition.WARM
        assert set(held.skills) == {"kept/SKILL.md"}
        assert b"description: second" in held.skills["kept/SKILL.md"]

        third = await self._acquire(client, self._bundle(tmp_path / "three"), first.session_id)

        assert (third.acquisition, held.skills) == (SandboxAcquisition.WARM, {})

    async def test_a_reused_container_loses_the_files_of_a_skill_disabled_since(self, tmp_path):
        client = FakeSandboxClient.opened()
        write_skill(tmp_path, "deploy", "x")
        catalog = folder_catalog(tmp_path)
        first = await self._acquire(client, SkillBundle(catalog), None)
        assert set(client.sessions[first.session_id].skills) == {"deploy/SKILL.md"}

        second = await self._acquire(client, SkillBundle(disabled_catalog(catalog)), first.session_id)

        assert second.acquisition is SandboxAcquisition.WARM
        assert client.sessions[first.session_id].skills == {}

    async def test_a_reused_container_reports_what_this_run_left_out(self, tmp_path):
        client = FakeSandboxClient.opened()
        (tmp_path / "skills" / "broken").mkdir(parents=True)

        session = await self._acquire(client, self._bundle(tmp_path / "skills"), await _running(client, None))

        assert session.skills.warnings == ["Cannot load skill 'broken': no readable SKILL.md"]

    @pytest.mark.parametrize("failing", ["rm -rf", "gzip -dc"], ids=["clearing", "refilling"])
    async def test_a_kept_container_that_cannot_be_refilled_is_replaced(self, tmp_path, failing):
        client = FakeSandboxClient.opened()
        prior_id = await _running(client, None)
        run_commands = client.run_commands

        async def fail_in_the_kept_one(session_id, request):
            client.responses.pop(failing, None)
            if session_id == prior_id:
                client.responses[failing] = (1, "Permission denied")
            return await run_commands(session_id, request)

        client.run_commands = fail_in_the_kept_one

        session = await self._acquire(client, self._bundle(tmp_path / "skills", plan="x"), prior_id)

        assert session.acquisition is SandboxAcquisition.SKILLS_FAILED
        assert prior_id not in client.sessions
        assert set(client.sessions[session.session_id].skills) == {"plan/SKILL.md"}

    @pytest.mark.parametrize("path", ["/workspace/tmp", "/workspace/.plugins/data"], ids=["tmp", "hook-data"])
    @pytest.mark.parametrize("prior_person", ["1", None], ids=["someone-else", "not-recorded"])
    async def test_a_kept_container_that_cannot_lose_another_persons_files_is_replaced(self, prior_person, path):
        client = FakeSandboxClient.opened({f"rm -rf {path};": (1, "Permission denied")})
        prior_id = await _running(client, None)
        session = _session(client)

        await session.acquire(
            prior_id=prior_id,
            prior_fingerprint=sandbox_spec().fingerprint,
            prior_person=prior_person,
            person_id=2,
            seed=_seed(),
        )

        assert session.acquisition is SandboxAcquisition.SKILLS_FAILED
        assert prior_id not in client.sessions

    async def test_a_fresh_container_that_cannot_hold_the_skills_fails_the_run_and_is_removed(self, tmp_path):
        client = FakeSandboxClient.opened()
        client.responses["gzip -dc"] = (1, "tar: not found")
        session = _session(client)

        with pytest.raises(RuntimeError, match="tar: not found"):
            await session.acquire(
                prior_id=None, prior_fingerprint=None, seed=_seed(), skills=self._bundle(tmp_path / "skills", plan="x")
            )

        assert (client.sessions, session.acquisition) == ({}, SandboxAcquisition.NOT_ACQUIRED)

    async def test_no_setup_step_names_a_skill_or_a_warning(self, tmp_path):
        (tmp_path / "skills" / "secret-broken").mkdir(parents=True)
        write_skill(tmp_path / "skills", "secret-plan", "x")
        progress = SetupProgress()
        session = SandboxSession(FakeSandboxClient.opened(), sandbox_spec(), progress=progress)
        ctx = _ctx(gitrepo=Mock(working_dir=str(tmp_path)), skills=folder_catalog(tmp_path / "skills"))

        await acquire_sandbox(session, ctx, {})

        assert session.skills.warnings
        assert "secret" not in str(progress.as_dict())


class TestClearSkillsCommand:
    def _clear(self, workspace: Path) -> None:
        command = _CLEAR_SKILLS_COMMAND.replace("/workspace", str(workspace))
        subprocess.run(["sh", "-c", command], check=True)  # noqa: S603, S607

        assert (workspace / "skills").is_dir()
        assert not (workspace / "skills").is_symlink()
        assert list((workspace / "skills").iterdir()) == []

    def test_clears_a_locked_folder_and_an_earlier_part(self, tmp_path):
        write_skill(tmp_path / "skills", "old", "x")
        (tmp_path / ".skills").mkdir()
        (tmp_path / ".skills" / "0.tar.gz").write_bytes(b"part")
        (tmp_path / "skills" / "old").chmod(0)

        self._clear(tmp_path)

        assert not (tmp_path / ".skills").exists()

    @pytest.mark.parametrize("path", ["skills", ".skills"])
    def test_removes_a_link_and_leaves_what_it_points_to(self, tmp_path, path):
        (tmp_path / "repo").mkdir()
        (tmp_path / "repo" / "a.py").write_text("x")
        (tmp_path / path).symlink_to(tmp_path / "repo")

        self._clear(tmp_path)

        assert (tmp_path / "repo" / "a.py").read_text() == "x"

    def test_replaces_a_file_and_creates_a_missing_folder(self, tmp_path):
        self._clear(tmp_path)
        (tmp_path / "skills").rmdir()
        (tmp_path / "skills").write_text("x")

        self._clear(tmp_path)


async def test_the_unpack_command_places_the_files_and_removes_the_part(tmp_path):
    source = tmp_path / "source"
    write_skill(source, "deploy", "Deploys", {"scripts/run.sh": "echo hi"})
    (source / "deploy" / "scripts" / "run.sh").chmod(0o755)
    client = FakeSandboxClient.opened()
    session = SandboxSession(client, sandbox_spec())
    skills = SkillBundle(folder_catalog(source))
    await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed(), skills=skills)
    [unpack] = [command for command in client.commands if "gzip -dc" in command]
    workspace = tmp_path / "workspace"
    (workspace / "skills").mkdir(parents=True)
    (workspace / ".skills").mkdir()
    [part] = skills.parts()
    (workspace / ".skills" / "0.tar.gz").write_bytes(part)

    command = ["sh", "-c", unpack.replace("/workspace", str(workspace))]
    await asyncio.to_thread(subprocess.run, command, check=True)

    placed = workspace / "skills" / "deploy"
    assert "Deploys" in (placed / "SKILL.md").read_text()
    assert (placed / "scripts" / "run.sh").read_text() == "echo hi"
    assert os.access(placed / "scripts" / "run.sh", os.X_OK)
    assert not os.access(placed / "SKILL.md", os.X_OK)
    assert list((workspace / ".skills").iterdir()) == []


def _extra_handle(slug: str, working_dir: Path) -> Mock:
    return Mock(repo_id=slug, repository=Mock(slug=slug), gitrepo=Mock(working_dir=str(working_dir)))


def test_repos_archive_keeps_same_named_repos_apart(tmp_path: Path):
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    for directory in (a_dir, b_dir):
        directory.mkdir()
        (directory / "x.py").write_text("x")

    members = _tar_members(_make_repos_archive({"group-a/utils": str(a_dir), "group-b/utils": str(b_dir)}))

    assert {"group-a/utils/x.py", "group-b/utils/x.py"} <= members.keys()
    assert {"group-a", "group-a/utils", "group-b", "group-b/utils"} <= {
        name for name, kind in members.items() if kind == tarfile.DIRTYPE
    }


async def test_acquire_seeds_extra_repos(tmp_path: Path):
    main_dir, mod_dir = tmp_path / "main", tmp_path / "mod"
    for directory in (main_dir, mod_dir):
        directory.mkdir()
        (directory / "README.md").write_text("x")
    client = FakeSandboxClient.opened()
    session = _session(client)
    ctx = _ctx(gitrepo=Mock(working_dir=str(main_dir)), extra_repos=(_extra_handle("g/mod", mod_dir),))

    await acquire_sandbox(session, ctx, {})

    seeded = client.sessions[session.session_id]
    assert seeded.repos_files == {"g/mod/README.md"}


async def test_seed_capability_error_removes_container():
    client = FakeSandboxClient.opened()
    client.seed_session = AsyncMock(side_effect=SandboxCapabilityError("no repos support"))
    session = _session(client)

    with pytest.raises(SandboxCapabilityError):
        await session.acquire(
            prior_id=None, prior_fingerprint=None, seed=AsyncMock(return_value=SessionSeed(b"r", b"x"))
        )

    [(session_id, force)] = client.calls_to("close_session")
    assert force is True
    assert session_id not in client.sessions


def _two_repo_source(main_token: str | None, mod_token: str | None):
    return AsyncMock(
        return_value=[
            GitEgressCredential.for_token(host="gitlab.com", token=main_token, path="/g/app.git"),
            GitEgressCredential.for_token(host="gitlab.com", token=mod_token, path="/g/mod.git"),
        ]
    )


class TestMultiRepoCredentials:
    async def test_provision_gives_each_repo_its_token(self):
        env_rule = EgressRule(host="api.example.com")
        spec = sandbox_spec(egress=EgressConfigRequest(policy=EgressPolicy(rules=[env_rule])))
        client = FakeSandboxClient.opened()
        session = SandboxSession(client, spec, credential_source=_two_repo_source("M", "S"))

        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())

        egress = client.sessions[session.session_id].request.egress
        assert [(rule.host, rule.inject, rule.path_prefix) for rule in egress.policy.rules] == [
            ("gitlab.com", PLATFORM_EGRESS_SECRET_NAME, "/g/app.git"),
            ("gitlab.com", f"{PLATFORM_EGRESS_SECRET_NAME}1", "/g/mod.git"),
            ("gitlab.com", PLATFORM_EGRESS_SECRET_NAME, None),
            ("api.example.com", None, None),
        ]
        assert len(_injected(egress)) == 2

    async def test_refresh_pushes_when_only_a_sibling_token_rotated(self):
        client = FakeSandboxClient.opened()
        started = with_platform_credentials(
            None,
            [
                GitEgressCredential.for_token(host="gitlab.com", token="M", path="/g/app.git"),  # noqa: S106
                GitEgressCredential.for_token(host="gitlab.com", token="S", path="/g/mod.git"),  # noqa: S106
            ],
        )
        session = acquired_session(
            client, await _running(client, started), egress=started, credential_source=_two_repo_source("M", "S2")
        )

        assert await session.refresh_credential() is True

        assert len(client.calls_to("update_egress")) == 1

    @pytest.mark.parametrize(
        "sibling_remint",
        [
            pytest.param(None, id="mint-failed"),
            pytest.param(
                GitEgressCredential.for_token(host="gitlab.com", token=None, path="/g/mod.git"), id="no-token"
            ),
        ],
    )
    async def test_refresh_keeps_a_siblings_held_token_when_its_remint_yields_none(self, sibling_remint):
        client = FakeSandboxClient.opened()
        main = GitEgressCredential.for_token(host="gitlab.com", token="M", path="/g/app.git")  # noqa: S106
        mod = GitEgressCredential.for_token(host="gitlab.com", token="S", path="/g/mod.git")  # noqa: S106
        source = AsyncMock(return_value=[main, mod])
        session = SandboxSession(client, sandbox_spec(), credential_source=source)
        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())
        rotated = GitEgressCredential.for_token(host="gitlab.com", token="M2", path="/g/app.git")  # noqa: S106
        source.return_value = [rotated, sibling_remint]

        assert await session.refresh_credential() is True

        source.assert_awaited_with(keep_going=True)
        ((_, pushed),) = client.calls_to("update_egress")
        assert pushed == with_platform_credentials(sandbox_spec().egress, [rotated, mod])

    async def test_refresh_skips_when_no_token_changed(self):
        client = FakeSandboxClient.opened()
        started = with_platform_credentials(
            None,
            [
                GitEgressCredential.for_token(host="gitlab.com", token="M", path="/g/app.git"),  # noqa: S106
                GitEgressCredential.for_token(host="gitlab.com", token="S", path="/g/mod.git"),  # noqa: S106
            ],
        )
        session = acquired_session(
            client, await _running(client, started), egress=started, credential_source=_two_repo_source("M", "S")
        )

        assert await session.refresh_credential() is False

        assert client.calls_to("update_egress") == []


class TestSubmodulesAndLfsInTheSeed:
    def _clone_with_submodule(self, tmp_path: Path) -> Path:
        from tests.unit_tests.submodule_repos import World, git

        world = World(tmp_path / "w")
        world.create("group/lib", {"f": "1\n"})
        world.create("group/app", submodules={"libs/lib": "../lib.git"})
        top = Path(world.clone("group/app").working_dir)
        git(top, "submodule", "update", "-q", "--init")
        return top

    def test_the_submodule_git_directory_and_gitfile_travel_and_status_is_clean(self, tmp_path: Path):
        from tests.unit_tests.submodule_repos import git

        top = self._clone_with_submodule(tmp_path)

        archive = _make_repo_archive(str(top))
        members = _tar_members(archive)
        copy = tmp_path / "copy"
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
            tf.extractall(copy, filter="tar")

        assert "libs/lib/.git" in members
        assert any(name.startswith(".git/modules/libs/lib/") for name in members)
        assert git(copy, "status", "--porcelain") == ""

    def test_the_lfs_object_store_is_left_out_of_both_archives(self, tmp_path: Path):
        top = self._clone_with_submodule(tmp_path)
        for store in (top / ".git/lfs/objects", top / ".git/modules/libs/lib/lfs/objects"):
            store.mkdir(parents=True)
            (store / "obj").write_bytes(b"content")
        (top / "lfs").mkdir()
        (top / "lfs/kept.txt").write_text("a worktree directory named lfs stays")

        for members in (
            _tar_members(_make_repo_archive(str(top))),
            {
                name.removeprefix("g/app/"): kind
                for name, kind in _tar_members(_make_repos_archive({"g/app": str(top)})).items()
            },
        ):
            assert not any(name.startswith((".git/lfs", ".git/modules/libs/lib/lfs")) for name in members)
            assert "lfs/kept.txt" in members
            assert ".git/HEAD" in members

    def test_hooks_are_left_out_of_both_archives(self, tmp_path: Path):
        top = self._clone_with_submodule(tmp_path)
        for hooks in (top / ".git/hooks", top / ".git/modules/libs/lib/hooks"):
            hooks.mkdir(parents=True, exist_ok=True)
            (hooks / "pre-push").write_text('#!/bin/sh\ngit lfs pre-push "$@"\n')
        (top / "hooks").mkdir()
        (top / "hooks/kept.txt").write_text("a worktree directory named hooks stays")

        for members in (
            _tar_members(_make_repo_archive(str(top))),
            {
                name.removeprefix("g/app/"): kind
                for name, kind in _tar_members(_make_repos_archive({"g/app": str(top)})).items()
            },
        ):
            assert not any(name.startswith((".git/hooks", ".git/modules/libs/lib/hooks")) for name in members)
            assert "hooks/kept.txt" in members

    def test_without_an_lfs_store_only_the_hooks_are_left_out(self, tmp_path: Path):
        top = self._clone_with_submodule(tmp_path)
        expected = set()
        for path in top.rglob("*"):
            relative = path.relative_to(top)
            if "hooks" not in relative.parts:
                expected.add(str(relative))

        assert set(_tar_members(_make_repo_archive(str(top)))) == expected


class TestAddRepository:
    @staticmethod
    def _credential(token: str, path: str) -> object:
        return GitEgressCredential.for_token(host="gitlab.com", token=token, path=path)

    async def test_a_submodule_credential_takes_a_slot_after_the_acquire_time_ones(self):
        client = FakeSandboxClient.opened()
        main, mod = self._credential("M", "/g/app.git"), self._credential("S", "/g/mod.git")
        session = SandboxSession(client, sandbox_spec(), credential_source=AsyncMock(return_value=[main, mod]))
        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())
        lib = self._credential("L", "/g/lib.git")
        mint = AsyncMock(return_value=lib)

        await session.aadd_repository(Mock(slug="g/lib"), mint)

        mint.assert_awaited_once_with()
        ((_, pushed),) = client.calls_to("update_egress")
        assert pushed == with_platform_credentials(sandbox_spec().egress, [main, mod, lib])

    async def test_it_pushes_even_right_after_a_refresh_and_reuses_its_slot(self):
        client = FakeSandboxClient.opened()
        main = self._credential("M", "/g/app.git")
        session = SandboxSession(client, sandbox_spec(), credential_source=AsyncMock(return_value=[main]))
        await session.acquire(prior_id=None, prior_fingerprint=None, seed=_seed())
        first, second = self._credential("L1", "/g/lib.git"), self._credential("L2", "/g/lib.git")

        await session.aadd_repository(Mock(slug="g/lib"), AsyncMock(return_value=first))
        await session.aadd_repository(Mock(slug="g/lib"), AsyncMock(return_value=second))

        pushes = [egress for _, egress in client.calls_to("update_egress")]
        assert pushes == [
            with_platform_credentials(sandbox_spec().egress, [main, first]),
            with_platform_credentials(sandbox_spec().egress, [main, second]),
        ]
