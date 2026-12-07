"""Dashboard Server - Async HTTP server for serving the web dashboard

Serves the HTML dashboard and provides JSON API for validator data.
Runs on port 8282 (separate from health_server on 8181).
"""

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Dict, Any, Optional

from aiohttp import web
from aiohttp.http_exceptions import BadHttpMessage

from .health_server import DEFAULT_STALENESS_THRESHOLD_SECONDS, freshness_state
from .version_check import detect_version


class _DropBadHttpMessageTraceback(logging.Filter):
    """Drop aiohttp ERROR records for malformed client requests.

    Scanners that speak HTTP/2 or send garbage make aiohttp raise BadHttpMessage
    (e.g. "Pause on PRI/Upgrade"). The ``aiohttp.server`` logger has no handler
    of its own, so the record reaches ``logging.lastResort`` and prints a bare
    traceback. Those requests never reach our handlers; real handler/server
    errors keep their traceback.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.exc_info:
            return True
        return not isinstance(record.exc_info[1], BadHttpMessage)


def _install_aiohttp_log_filter() -> None:
    """Install the malformed-request filter once on the aiohttp server logger."""
    aiohttp_logger = logging.getLogger("aiohttp.server")
    if not any(
        isinstance(existing, _DropBadHttpMessageTraceback)
        for existing in aiohttp_logger.filters
    ):
        aiohttp_logger.addFilter(_DropBadHttpMessageTraceback())


class DashboardServer:
    """
    Async HTTP server for the web dashboard.

    Routes:
    - GET /          -> Serve index.html (dashboard UI)
    - GET /health    -> JSON API (validator data for dashboard)
    - GET /style.css -> Serve CSS stylesheet
    - GET /app.js    -> Serve JavaScript application

    Usage:
        server = DashboardServer(port=8282)
        server.start()
        # ... update validator data as needed ...
        server.update_validators(validator_data)
        # ... when done ...
        server.stop()
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 8282):
        self.host = host
        self.port = port
        self.app: Optional[web.Application] = None
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._validators_data: Dict[str, Dict[str, Any]] = {}
        self._monitor_status: str = "unknown"
        self._uptime_seconds: float = 0.0
        self._last_check: float = time.time()  # monitor-loop heartbeat
        self._staleness_threshold: float = DEFAULT_STALENESS_THRESHOLD_SECONDS
        self._version: str = detect_version()
        self._lock = threading.Lock()

        # Path to static files
        self._static_dir = Path(__file__).parent / "static"

    async def _get_index(self, request: web.Request) -> web.Response:
        """Serve index.html with version-stamped asset URLs"""
        index_path = self._static_dir / "index.html"
        if not index_path.exists():
            return web.Response(
                text="<html><body><h1>Dashboard not found</h1><p>Static files not installed.</p></body></html>",
                content_type="text/html",
                status=404
            )

        with open(index_path, "r", encoding="utf-8") as f:
            content = f.read()

        # style.css / app.js are served immutable (max-age=1y), so their URLs
        # must change whenever the release changes - otherwise a browser or an
        # edge proxy keeps the old assets for a year and the dashboard silently
        # renders the previous design. The HTML itself is revalidated on every
        # load, so stamping the running version here is enough.
        version = detect_version()
        content = content.replace('href="style.css"', f'href="style.css?v={version}"')
        content = content.replace('src="app.js"', f'src="app.js?v={version}"')

        return web.Response(
            text=content,
            content_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )

    async def _get_health(self, request: web.Request) -> web.Response:
        """Return JSON with validator data for dashboard consumption

        Always 200: this endpoint feeds the browser dashboard, which treats a
        non-200 as "no data". Process freshness is reported in the body so an
        external watchdog can read it from here too (the health_server on 8181
        is the endpoint that turns staleness into a status code).
        """
        with self._lock:
            data = {
                "status": self._monitor_status,
                "uptime_seconds": round(self._uptime_seconds, 2),
                "version": self._version,
                "validators": dict(self._validators_data),
                "last_check": self._last_check,
                "check_age_seconds": round(time.time() - self._last_check, 2),
                "freshness": freshness_state(self._last_check, self._staleness_threshold),
            }

        return web.json_response(data)

    async def _get_style_css(self, request: web.Request) -> web.Response:
        """Serve style.css"""
        css_path = self._static_dir / "style.css"
        if not css_path.exists():
            return web.Response(text="/* CSS not found */", content_type="text/css", status=404)

        with open(css_path, "r", encoding="utf-8") as f:
            content = f.read()

        return web.Response(
            text=content,
            content_type="text/css",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    async def _get_app_js(self, request: web.Request) -> web.Response:
        """Serve app.js"""
        js_path = self._static_dir / "app.js"
        if not js_path.exists():
            return web.Response(text="// JavaScript not found", content_type="application/javascript", status=404)

        with open(js_path, "r", encoding="utf-8") as f:
            content = f.read()

        return web.Response(
            text=content,
            content_type="application/javascript",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    def update_validators(
        self,
        validators: Dict[str, Dict[str, Any]],
        status: str = "healthy",
        uptime_seconds: float = 0.0,
        loop_tick: Optional[float] = None,
    ) -> None:
        """
        Update the validator data for the /health endpoint.

        Args:
            validators: Dict of validator name -> {state, healthy, height, peers, fails, huginn_data, network, ...}
            status: Overall monitor status ("healthy", "unhealthy", "unknown")
            uptime_seconds: Monitor uptime in seconds
            loop_tick: Monitor-loop heartbeat timestamp (None to keep current)
        """
        with self._lock:
            # Copy each validator dict, not just the outer mapping: the monitor
            # loop mutates its own per-validator dicts between iterations, and the
            # aiohttp serializer runs outside this lock.
            self._validators_data = {
                name: dict(data) for name, data in validators.items()
            }
            self._monitor_status = status
            self._uptime_seconds = uptime_seconds
            if loop_tick is not None:
                self._last_check = loop_tick

    def _create_app(self) -> web.Application:
        """Create and configure the aiohttp application"""
        app = web.Application()

        # Register routes
        app.router.add_get("/", self._get_index)
        app.router.add_get("/health", self._get_health)
        app.router.add_get("/style.css", self._get_style_css)
        app.router.add_get("/app.js", self._get_app_js)

        return app

    def _run_server(self) -> None:
        """Run the async server in a dedicated event loop"""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        try:
            self.app = self._create_app()
            self.runner = web.AppRunner(self.app)

            self._loop.run_until_complete(self.runner.setup())

            self.site = web.TCPSite(self.runner, self.host, self.port)
            self._loop.run_until_complete(self.site.start())

            # Keep the event loop running
            self._loop.run_forever()
        finally:
            # Cleanup on exit
            if self.runner:
                self._loop.run_until_complete(self.runner.cleanup())
            self._loop.close()

    def start(self) -> None:
        """Start the dashboard server in a background thread"""
        if self._thread is not None and self._thread.is_alive():
            return  # Already running

        _install_aiohttp_log_filter()
        self._thread = threading.Thread(target=self._run_server, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the dashboard server gracefully"""
        if self._loop and self._thread and self._thread.is_alive():
            # Schedule stop on the event loop
            self._loop.call_soon_threadsafe(self._loop.stop)

            # Wait for thread to finish
            self._thread.join(timeout=5.0)

        self._thread = None
        self._loop = None
        self.app = None
        self.runner = None
        self.site = None

    def is_running(self) -> bool:
        """Check if server is running"""
        return self._thread is not None and self._thread.is_alive()
