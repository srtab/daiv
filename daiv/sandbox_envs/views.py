from __future__ import annotations

import json
import logging

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.views import View
from django.views.decorators.vary import vary_on_headers
from django.views.generic import ListView

from asgiref.sync import async_to_sync

from core.mixins import AdminRequiredMixin
from core.sandbox.capabilities import SandboxCapabilityProbe
from core.utils import is_htmx
from sandbox_envs.forms import SandboxEnvironmentForm
from sandbox_envs.models import SandboxEnvironment
from sandbox_envs.services import build_env_trigger, humanise_global_default

logger = logging.getLogger("daiv.sandbox_envs")


def _redirect_with_open(action: str, env_id=None):
    """Redirect to the list with ``?open=<action>[:<id>]`` which the list
    template's script reads to open the drawer or the delete dialog for deep links."""
    suffix = f"{action}:{env_id}" if env_id else action
    return redirect(f"{reverse('sandbox_envs:list')}?open={suffix}")


class EnvListView(LoginRequiredMixin, ListView):
    template_name = "sandbox_envs/list.html"
    context_object_name = "user_envs"

    def get_queryset(self):
        return SandboxEnvironment.objects.user_envs(self.request.user)  # ty: ignore[missing-attribute]

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        ctx["global_envs"] = SandboxEnvironment.objects.global_envs()  # ty: ignore[missing-attribute]
        ctx["is_admin"] = self.request.user.is_admin  # ty: ignore[missing-attribute]
        ctx["global_default_summary"] = humanise_global_default()
        return ctx


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class EnvFormView(LoginRequiredMixin, View):
    """Drawer-only create / edit. Dispatches on the presence of ``pk`` in
    ``kwargs``. Non-HTMX GET redirects to the list with ``?open=`` so deep
    links open the drawer client-side."""

    http_method_names = ["get", "post"]

    def get_object(self):
        pk = self.kwargs.get("pk")
        if pk is None:
            return None
        return SandboxEnvironment.objects.scoped_get(self.request.user, pk)  # ty: ignore[missing-attribute]

    @staticmethod
    def _is_default_form(instance) -> bool:
        return bool(instance and instance.is_global_default)

    def _make_form(self, *, instance, data=None):
        # The drawer opens over other forms, such as a schedule's, that already hold `id_name`.
        return SandboxEnvironmentForm(
            data,
            instance=instance,
            user=self.request.user,
            is_admin=self.request.user.is_admin,  # ty: ignore[missing-attribute]
            auto_id="id_env_%s",
        )

    @cached_property
    def _global_default_summary(self):
        return humanise_global_default()

    @staticmethod
    def _docker_unsupported() -> bool:
        """Whether the sandbox service says it cannot run Docker; not when it could not be asked."""
        status = async_to_sync(SandboxCapabilityProbe().aget)()
        return status is not None and not status.docker

    def _render(self, form, *, instance):
        return render(
            self.request,
            "sandbox_envs/_form_body.html",
            {
                "form": form,
                "object": instance,
                "show_delete": instance is not None,
                "is_default_form": self._is_default_form(instance),
                "global_default_summary": self._global_default_summary,
                "docker_unsupported": self._docker_unsupported(),
            },
        )

    def get(self, request, **_kw):
        instance = self.get_object()
        if not is_htmx(request):
            action = "edit" if instance else "create"
            return _redirect_with_open(action, env_id=instance.id if instance else None)
        return self._render(self._make_form(instance=instance), instance=instance)

    def post(self, request, **_kw):
        instance = self.get_object()
        form = self._make_form(instance=instance, data=request.POST)
        if not form.is_valid():
            return self._render(form, instance=instance)
        try:
            env = form.save()
        except ValidationError as err:
            # full_clean() inside save() raises core.exceptions.ValidationError,
            # which is_valid() didn't catch; the form routes it to the matching field.
            form.add_error(None, err)
            return self._render(form, instance=instance)
        action = "updated" if instance else "created"
        return HttpResponse(status=204, headers={"HX-Trigger": json.dumps(build_env_trigger(env, action))})


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class EnvDeleteView(LoginRequiredMixin, View):
    http_method_names = ["get", "post"]

    def get_object(self):
        return SandboxEnvironment.objects.scoped_get(self.request.user, self.kwargs["pk"])  # ty: ignore[missing-attribute]

    def get(self, request, **_kw):
        env = self.get_object()
        if not is_htmx(request):
            return _redirect_with_open("delete", env_id=env.id)
        _, blocked = env.can_delete()
        return render(request, "sandbox_envs/_delete_body.html", {"object": env, "delete_error": blocked})

    def post(self, request, **_kw):
        env = self.get_object()
        ok, msg = env.can_delete()
        if not ok:
            return render(request, "sandbox_envs/_delete_body.html", {"object": env, "delete_error": msg})
        # Snapshot the trigger payload before the row goes away.
        payload = build_env_trigger(env, "deleted")
        env.delete()
        return HttpResponse(status=204, headers={"HX-Trigger": json.dumps(payload)})


class EnvSetDefaultView(AdminRequiredMixin, View):
    """On HTMX requests, swaps the ``#global-envs`` fragment in place; otherwise
    redirects to the list (covers no-JS / direct curl flows)."""

    http_method_names = ["post"]

    def post(self, request, pk):
        env = get_object_or_404(SandboxEnvironment.objects.global_envs(), pk=pk)  # ty: ignore[missing-attribute]
        try:
            env.promote_as_default()
        except ValidationError as err:
            # promote_as_default re-reads under FOR UPDATE; ValidationError here
            # means a concurrent admin deleted or rescoped the row mid-flight.
            logger.warning("set-default conflict for env_id=%s: %s", pk, err)
            return HttpResponse(err.messages[0] if err.messages else "Conflict", status=409)
        if is_htmx(request):
            return render(
                request,
                "sandbox_envs/_global_envs.html",
                {"global_envs": SandboxEnvironment.objects.global_envs(), "is_admin": request.user.is_admin},  # ty: ignore[missing-attribute]
            )
        return redirect("sandbox_envs:list")
