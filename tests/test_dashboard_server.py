"""Tests for the monitor dashboard HTTP server (port 8282)"""

import json
import logging
import sys
import time
import urllib.request

from aiohttp.http_exceptions import BadHttpMessage

from monad_monitor.dashboard_server import (
    DashboardServer,
    _DropBadHttpMessageTraceback,
    _install_aiohttp_log_filter,
)

DASHBOARD_PORT = 18091
DASHBOARD_INDEX_PORT = 18092


class TestBadRequestLogFilter:
    """Malformed scanner requests must not dump bare tracebacks."""

    @staticmethod
    def _record(exc_info):
        return logging.LogRecord(
            "aiohttp.server",
            logging.ERROR,
            __file__,
            1,
            "Error handling request from %s",
            ("66.132.186.197",),
            exc_info,
        )

    def test_drops_bad_http_message(self):
        exc = BadHttpMessage("Pause on PRI/Upgrade")
        record = self._record((BadHttpMessage, exc, None))

        assert _DropBadHttpMessageTraceback().filter(record) is False

    def test_keeps_real_handler_error(self):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            exc_info = sys.exc_info()
        record = self._record(exc_info)

        assert _DropBadHttpMessageTraceback().filter(record) is True

    def test_install_is_idempotent(self):
        aiohttp_logger = logging.getLogger("aiohttp.server")

        _install_aiohttp_log_filter()
        _install_aiohttp_log_filter()

        installed = [
            f for f in aiohttp_logger.filters
            if isinstance(f, _DropBadHttpMessageTraceback)
        ]
        assert len(installed) == 1


class TestDashboardServerHealth:
    """Dashboard /health feeds the web UI and any external probe"""

    def test_health_reports_version_from_env_and_validators(self, monkeypatch):
        """Version comes from MONITOR_VERSION, not a hardcoded string"""
        monkeypatch.setenv("MONITOR_VERSION", "9.9.9")
        server = DashboardServer(host="127.0.0.1", port=DASHBOARD_PORT)
        server.start()
        try:
            server.update_validators(
                {"Validator1": {"state": "active", "healthy": True}},
                status="healthy",
                uptime_seconds=12.5,
            )

            data = None
            deadline = time.time() + 5
            while time.time() < deadline and data is None:
                try:
                    url = f"http://127.0.0.1:{DASHBOARD_PORT}/health"
                    with urllib.request.urlopen(url, timeout=2) as response:
                        data = json.loads(response.read().decode())
                except Exception:
                    time.sleep(0.1)

            assert data is not None, "dashboard /health did not respond"
            assert data["version"] == "9.9.9"
            assert data["status"] == "healthy"
            assert data["validators"]["Validator1"]["state"] == "active"
        finally:
            server.stop()

    def test_health_reports_loop_freshness(self, monkeypatch):
        """The public dashboard payload carries the monitor-loop heartbeat

        This endpoint is reached from the internet in production, so a watchdog
        pointed at it must be able to tell a live monitor from a wedged one
        without relying on the 8181 status code.
        """
        monkeypatch.setenv("MONITOR_VERSION", "9.9.9")
        server = DashboardServer(host="127.0.0.1", port=DASHBOARD_PORT)
        server.start()
        try:
            server.update_validators(
                {"Validator1": {"state": "active", "healthy": True}},
                status="healthy",
                uptime_seconds=12.5,
                loop_tick=time.time() - 2,
            )

            data = None
            deadline = time.time() + 5
            while time.time() < deadline and data is None:
                try:
                    url = f"http://127.0.0.1:{DASHBOARD_PORT}/health"
                    with urllib.request.urlopen(url, timeout=2) as response:
                        data = json.loads(response.read().decode())
                except Exception:
                    time.sleep(0.1)

            assert data is not None, "dashboard /health did not respond"
            assert data["freshness"] == "ok"
            assert 1.0 <= data["check_age_seconds"] <= 4.0
        finally:
            server.stop()

    def test_index_stamps_asset_urls_with_running_version(self, monkeypatch):
        """style.css / app.js are immutable-cached, so their URLs must carry
        the running version; otherwise a release never reaches the browser."""
        monkeypatch.setenv("MONITOR_VERSION", "9.9.9")
        server = DashboardServer(host="127.0.0.1", port=DASHBOARD_INDEX_PORT)
        server.start()
        try:
            html = None
            deadline = time.time() + 5
            while time.time() < deadline and html is None:
                try:
                    url = f"http://127.0.0.1:{DASHBOARD_INDEX_PORT}/"
                    with urllib.request.urlopen(url, timeout=2) as response:
                        html = response.read().decode()
                except Exception:
                    time.sleep(0.1)

            assert html is not None, "dashboard index did not respond"
            assert 'href="style.css?v=9.9.9"' in html
            assert 'src="app.js?v=9.9.9"' in html
        finally:
            server.stop()
