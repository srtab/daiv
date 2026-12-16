"""
ASGI config for daiv project.

Combines the Django ASGI application with the MCP server under /mcp.
The MCP streamable HTTP app includes built-in OAuth2 token validation
via MCPServer's auth system (token_verifier + AuthSettings).

For more information on this file, see
https://docs.djangoproject.com/en/stable/howto/deployment/asgi/
"""

import asyncio
import contextvars
import logging
import os
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from django.core.asgi import get_asgi_application
from django.db import close_old_connections, connections

from asgiref.sync import ThreadSensitiveContext, sync_to_async
from starlette.responses import JSONResponse

if TYPE_CHECKING:
    from types import FrameType

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "daiv.settings.production")

logger = logging.getLogger("daiv.asgi")

# Interrupted chat runs get this long to record their end; with the server's own exit it fits in
# Docker's default 10s stop grace period.
CHAT_RUN_END_TIMEOUT_S = 5.0

# Django ASGI application must be initialized before importing MCP server
# to ensure Django apps are loaded.
django_application = get_asgi_application()

_mcp_application: ASGIApp | None = None
_mcp_lock = threading.Lock()


def _get_mcp_application() -> ASGIApp:
    """
    Lazily build the MCP ASGI application.

    The Starlette app returned by MCPServer includes built-in auth middleware,
    the /.well-known/oauth-protected-resource metadata endpoint, and a
    lifespan that manages the MCP session manager.
    """
    global _mcp_application
    if _mcp_application is not None:
        return _mcp_application

    with _mcp_lock:
        if _mcp_application is not None:
            return _mcp_application

        from mcp.server.transport_security import TransportSecuritySettings
        from mcp_api.server import mcp

        _mcp_application = mcp.streamable_http_app(
            stateless_http=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)
        )
        return _mcp_application


def _is_mcp_path(path: str) -> bool:
    """Check if the request path should be routed to the MCP application.

    Includes the RFC 9728 protected resource metadata path served by the MCP SDK's built-in auth.
    """
    return path == "/mcp" or path.startswith("/mcp/") or path == "/.well-known/oauth-protected-resource/mcp"


class Application:
    """Combined ASGI application that dispatches MCP paths to the MCP server, everything else to Django.

    It also closes the process's SSE streams and interrupts its chat runs when the server is told to exit.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            receive = self._acting_on_lifespan(receive)
            # Forward lifespan events to the MCP Starlette app, which manages
            # the session manager startup/shutdown via its built-in lifespan.
            try:
                mcp_app = _get_mcp_application()
            except Exception:
                logger.exception("Failed to initialize MCP application during lifespan")
                # Complete the lifespan so the server doesn't hang — MCP will be
                # unavailable but Django keeps working.
                await receive()  # lifespan.startup
                await send({"type": "lifespan.startup.complete"})
                await receive()  # lifespan.shutdown
                await send({"type": "lifespan.shutdown.complete"})
                return
            await mcp_app(scope, receive, send)
            return

        # uvicorn can start a request in the context of the previous one on its connection (python/cpython#140947):
        # it would run on that request's thread, which ends first and takes the database connection with it.
        await asyncio.create_task(self._serve(scope, receive, send), context=contextvars.Context())

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] in ("http", "websocket") and _is_mcp_path(path):
            try:
                mcp_app = _get_mcp_application()
            except Exception:
                logger.exception("MCP application unavailable")
                if scope["type"] == "http":
                    response = JSONResponse({"error": "MCP endpoint is temporarily unavailable."}, status_code=503)
                    await response(scope, receive, send)
                return
            await _dispatch_with_connection_management(mcp_app, scope, receive, send)
        else:
            await self._serve_django(scope, receive, send)

    @staticmethod
    async def _serve_django(scope: Scope, receive: Receive, send: Send) -> None:
        """Run Django on a thread of the request's own, and close that thread's connections after its last work.

        Django's own cleanup is not always last: when the client disconnects as a sync middleware hands over to async
        code, ``request_finished`` runs before the view, which then opens a connection the pool never gets back.
        """
        thread = ThreadPoolExecutor(max_workers=1)
        try:
            async with ThreadSensitiveContext(executor=thread):
                try:
                    await django_application(scope, receive, send)
                finally:
                    # Shielded: cancelling the wait would take the close off the thread's queue.
                    await asyncio.shield(asyncio.wrap_future(thread.submit(connections.close_all)))
        finally:
            thread.shutdown(wait=False)

    def _acting_on_lifespan(self, receive: Receive) -> Receive:
        """``receive`` for the lifespan protocol, acting on each message before the MCP app gets it: at startup, stop
        the live work as soon as an exit signal arrives; at shutdown, stop it and wait for the interrupted runs."""

        async def receive_and_act() -> Message:
            message = await receive()
            if message["type"] == "lifespan.startup":
                self._stop_live_work_on_exit_signals()
            elif message["type"] == "lifespan.shutdown":
                from chat.api.runner import supervisor
                from core.sse import open_streams

                open_streams.close_all()
                await supervisor.shutdown(timeout=CHAT_RUN_END_TIMEOUT_S)
            return message

        return receive_and_act

    def _stop_live_work_on_exit_signals(self) -> None:
        """Chain onto the server's SIGINT and SIGTERM handlers, which uvicorn installs before the lifespan starts.

        The lifespan's shutdown comes only after every open response has finished, too late for streams that never
        finish on their own. A signal left to its default action is not chained: it ends the process at once.
        """
        if threading.current_thread() is not threading.main_thread():
            return
        loop = asyncio.get_running_loop()
        for exit_signal in (signal.SIGINT, signal.SIGTERM):
            server_handler = signal.getsignal(exit_signal)
            if not callable(server_handler):
                continue

            def handler(signum: int, frame: FrameType | None, server_handler=server_handler) -> None:
                loop.call_soon_threadsafe(self._stop_live_work)
                server_handler(signum, frame)

            signal.signal(exit_signal, handler)

    @staticmethod
    def _stop_live_work() -> None:
        from chat.api.runner import supervisor
        from core.sse import open_streams

        open_streams.close_all()
        supervisor.interrupt_all()


async def _dispatch_with_connection_management(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
    """
    Dispatch to a non-Django ASGI app with Django database connection lifecycle management.

    Django's request_started/request_finished signals call close_old_connections() to reset
    health-check state and return stale connections to the pool. Non-Django ASGI sub-apps
    bypass these signals, so database connections cached in sync_to_async worker threads
    never get their health_check_done flag reset — causing OperationalError on stale connections.

    This mirrors Django's own request lifecycle by calling close_old_connections() before and
    after dispatching, in the same thread used by sync_to_async (thread_sensitive=True by default).
    """
    await sync_to_async(close_old_connections)()
    try:
        await app(scope, receive, send)
    finally:
        try:
            await sync_to_async(close_old_connections)()
        except Exception:
            logger.warning("Failed to close old database connections after MCP dispatch", exc_info=True)


application = Application()
