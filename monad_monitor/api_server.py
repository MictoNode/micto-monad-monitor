"""FastAPI backend for monitoring dashboard."""
import asyncio
import hmac
import math
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cachetools
import httpx
import jwt
from fastapi import Depends, FastAPI, HTTPException, Request, Response

from .logger import warning

# Failed-login budget. The dashboard has a single shared password, so a per-IP
# limit is close to useless (source addresses rotate for free, and a reverse
# proxy already collapses every client onto one address) - the cap is global
# instead, which fixes the number of guesses per window. It is consulted only
# *after* the password is verified, so the operator's correct password always
# gets through and an attacker can merely saturate their own guessing.
LOGIN_FAILURE_LIMIT = 10
LOGIN_FAILURE_WINDOW_SECONDS = 900

# DASHBOARD_COOKIE_SECURE modes
COOKIE_SECURE_MODES = ("auto", "always", "never")

# The dashboard is one self-contained page: its only external origin is the
# charting CDN, and it needs no framing, objects, or forms. 'unsafe-inline' is
# required because the UI ships as a single inline <script> plus two onclick
# attributes - so XSS mitigation is NOT among the gains here; nosniff, framing
# and object/base restrictions, and pinning the script origin are.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def _safe_float(v) -> float | None:
    """Convert to float, return None for NaN/Inf (not JSON-serializable)."""
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError):
        return None


def verify_password(plain: str, stored: str) -> bool:
    """Compare the submitted password in constant time."""
    return hmac.compare_digest(plain.encode("utf-8"), stored.encode("utf-8"))


def request_is_https(request: Request) -> bool:
    """Whether the browser reached us over HTTPS, honoring a proxy's header.

    ``request.url.scheme`` cannot see through the reverse proxy in the shipped
    deployment (uvicorn's trusted-proxy list is localhost while Docker NAT
    rewrites the source address), so X-Forwarded-Proto is read directly.
    Trusting that header can only harden the cookie: a spoofed "https" marks
    the cookie Secure, which merely stops a plain-HTTP origin from storing it.
    It can never downgrade an HTTPS session.
    """
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"


def create_access_token(secret: str, expires_delta: int = 86400) -> str:
    now = datetime.now(timezone.utc)
    expire = now + timedelta(seconds=expires_delta)
    payload = {"exp": expire, "iat": now}
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_token(token: str, secret: str) -> dict:
    return jwt.decode(token, secret, algorithms=["HS256"])


PROMETHEUS_QUERIES = {
    # Consensus & Execution
    "block_height": 'monad_execution_ledger_block_num{{name="{name}"}}',
    "block_time": '1000 / rate(monad_execution_ledger_block_num{{name="{name}"}}[5m])',
    "commit_rate": 'rate(monad_state_consensus_events_commit_block{{name="{name}"}}[5m])',
    "tx_throughput": 'rate(monad_execution_ledger_num_tx_commits{{name="{name}"}}[5m])',
    "consensus_votes": 'rate(monad_state_consensus_events_created_vote{{name="{name}"}}[5m])',
    "consensus_vote_received": 'rate(monad_state_consensus_events_vote_received{{name="{name}"}}[5m])',
    "consensus_handle_proposal": 'rate(monad_state_consensus_events_handle_proposal{{name="{name}"}}[5m])',
    "consensus_qc": 'rate(monad_state_consensus_events_process_qc{{name="{name}"}}[5m])',
    "consensus_tc": 'rate(monad_state_consensus_events_process_tc{{name="{name}"}}[5m])',
    "tc_ratio": 'rate(monad_state_consensus_events_process_tc{{name="{name}"}}[5m]) / clamp_min(rate(monad_state_consensus_events_process_qc{{name="{name}"}}[5m]) + rate(monad_state_consensus_events_process_tc{{name="{name}"}}[5m]), 0.0001)',
    "consensus_local_timeout": 'rate(monad_state_consensus_events_local_timeout{{name="{name}"}}[5m])',
    "consensus_bad_state_root": 'rate(monad_state_consensus_events_rx_bad_state_root{{name="{name}"}}[5m])',
    "consensus_execution_lagging": 'rate(monad_state_consensus_events_rx_execution_lagging{{name="{name}"}}[5m])',
    "consensus_failed_txn": 'rate(monad_state_consensus_events_failed_txn_validation{{name="{name}"}}[5m])',
    "consensus_out_of_order": 'rate(monad_state_consensus_events_out_of_order_proposals{{name="{name}"}}[5m])',
    "consensus_invalid_leader": 'rate(monad_state_consensus_events_invalid_proposal_round_leader{{name="{name}"}}[5m])',
    "consensus_remote_timeout": 'rate(monad_state_consensus_events_remote_timeout_msg{{name="{name}"}}[5m])',
    "validation_invalid_sig": 'rate(monad_state_validation_errors_invalid_signature{{name="{name}"}}[5m])',
    "validation_insufficient_stake": 'rate(monad_state_validation_errors_insufficient_stake{{name="{name}"}}[5m])',
    "validation_invalid_author": 'rate(monad_state_validation_errors_invalid_author{{name="{name}"}}[5m])',
    "validation_invalid_epoch": 'rate(monad_state_validation_errors_invalid_epoch{{name="{name}"}}[5m])',
    "validation_invalid_seq": 'rate(monad_state_validation_errors_invalid_seq_num{{name="{name}"}}[5m])',
    "validation_not_well_formed": 'rate(monad_state_validation_errors_not_well_formed_sig{{name="{name}"}}[5m])',
    "vote_delay_p50": 'monad_state_vote_delay_ready_after_timer_start_p50_ms{{name="{name}"}}',
    "vote_delay_p90": 'monad_state_vote_delay_ready_after_timer_start_p90_ms{{name="{name}"}}',
    "vote_delay_p99": 'monad_state_vote_delay_ready_after_timer_start_p99_ms{{name="{name}"}}',
    # Peer & Network
    "peers": 'monad_peer_disc_num_peers{{name="{name}"}}',
    "upstream_validators": 'monad_peer_disc_num_upstream_validators{{name="{name}"}}',
    "downstream_fullnodes": 'monad_peer_disc_num_downstream_fullnodes{{name="{name}"}}',
    "pending_peers": 'monad_peer_disc_num_pending_peers{{name="{name}"}}',
    "peer_ping_timeout": 'rate(monad_peer_disc_ping_timeout{{name="{name}"}}[5m])',
    "peer_lookup_timeout": 'rate(monad_peer_disc_lookup_timeout{{name="{name}"}}[5m])',
    "peer_rate_limited": 'rate(monad_peer_disc_rate_limited{{name="{name}"}}[5m])',
    "peer_drop_ping": 'rate(monad_peer_disc_drop_ping{{name="{name}"}}[5m])',
    "peer_retry_lookup": 'rate(monad_peer_disc_retry_lookup_request{{name="{name}"}}[5m])',
    "peer_send_ping": 'rate(monad_peer_disc_send_ping{{name="{name}"}}[5m])',
    "peer_recv_pong": 'rate(monad_peer_disc_recv_pong{{name="{name}"}}[5m])',
    "peer_send_lookup": 'rate(monad_peer_disc_send_lookup_request{{name="{name}"}}[5m])',
    "peer_recv_lookup_response": 'rate(monad_peer_disc_recv_lookup_response{{name="{name}"}}[5m])',
    # Raptorcast
    "raptor_primary_latency": 'monad_bft_raptorcast_udp_primary_broadcast_latency_p99_ms{{name="{name}"}}',
    "raptor_secondary_latency": 'monad_bft_raptorcast_udp_secondary_broadcast_latency_p99_ms{{name="{name}"}}',
    "raptor_authed_rx": 'rate(monad_raptorcast_auth_authenticated_udp_bytes_read{{name="{name}"}}[5m])',
    "raptor_authed_tx": 'rate(monad_raptorcast_auth_authenticated_udp_bytes_written{{name="{name}"}}[5m])',
    "raptor_non_authed_rx": 'rate(monad_raptorcast_auth_non_authenticated_udp_bytes_read{{name="{name}"}}[5m])',
    "raptor_decoded": 'rate(monad_raptorcast_decoding_cache_decoded{{name="{name}"}}[5m])',
    "raptor_cache_hit": 'rate(monad_raptorcast_decoding_cache_decoded_hit{{name="{name}"}}[5m])',
    "raptor_pending_hit": 'rate(monad_raptorcast_decoding_cache_pending_hit{{name="{name}"}}[5m])',
    "raptor_new_entry": 'rate(monad_raptorcast_decoding_cache_new_entry{{name="{name}"}}[5m])',
    "raptor_total_messages": 'rate(monad_raptorcast_total_messages_received{{name="{name}"}}[5m])',
    "raptor_recv_errors": 'rate(monad_raptorcast_total_recv_errors{{name="{name}"}}[5m])',
    "raptor_insertions": 'rate(monad_raptorcast_decoding_cache_p2p_total_insertions{{name="{name}"}}[5m])',
    # Txpool
    "txpool_txs": 'monad_bft_txpool_pool_tracked_txs{{name="{name}"}}',
    "txpool_addresses": 'monad_bft_txpool_pool_tracked_addresses{{name="{name}"}}',
    "txpool_owned_inserts": 'rate(monad_bft_txpool_pool_insert_owned_txs{{name="{name}"}}[5m])',
    "txpool_forwarded_inserts": 'rate(monad_bft_txpool_pool_insert_forwarded_txs{{name="{name}"}}[5m])',
    "txpool_committed_removals": 'rate(monad_bft_txpool_pool_tracked_remove_committed_txs{{name="{name}"}}[5m])',
    "txpool_expired_evictions": 'rate(monad_bft_txpool_pool_tracked_evict_expired_txs{{name="{name}"}}[5m])',
    "txpool_drop_nonce": 'rate(monad_bft_txpool_pool_drop_nonce_too_low{{name="{name}"}}[5m])',
    "txpool_drop_fee": 'rate(monad_bft_txpool_pool_drop_fee_too_low{{name="{name}"}}[5m])',
    "txpool_drop_balance": 'rate(monad_bft_txpool_pool_drop_insufficient_balance{{name="{name}"}}[5m])',
    "txpool_drop_full": 'rate(monad_bft_txpool_pool_drop_pool_full{{name="{name}"}}[5m])',
    "txpool_drop_replaced": 'rate(monad_bft_txpool_pool_drop_replaced_by_higher_priority{{name="{name}"}}[5m])',
    "txpool_drop_existing": 'rate(monad_bft_txpool_pool_drop_existing_higher_priority{{name="{name}"}}[5m])',
    "txpool_drop_sig": 'rate(monad_bft_txpool_pool_drop_invalid_signature{{name="{name}"}}[5m])',
    "txpool_drop_malformed": 'rate(monad_bft_txpool_pool_drop_not_well_formed{{name="{name}"}}[5m])',
    "txpool_drop_not_ready": 'rate(monad_bft_txpool_pool_drop_pool_not_ready{{name="{name}"}}[5m])',
    # RPC (monad-rpc metrics endpoint, 9144 — its own Prometheus target)
    "rpc_active": 'sum(monad_rpc_active_requests{{name="{name}"}})',
    "rpc_exec_p50": 'histogram_quantile(0.50, sum by(le) (rate(monad_rpc_execution_duration_seconds_bucket{{type="total",name="{name}"}}[5m])))',
    "rpc_exec_p95": 'histogram_quantile(0.95, sum by(le) (rate(monad_rpc_execution_duration_seconds_bucket{{type="total",name="{name}"}}[5m])))',
    "rpc_exec_p99": 'histogram_quantile(0.99, sum by(le) (rate(monad_rpc_execution_duration_seconds_bucket{{type="total",name="{name}"}}[5m])))',
    "rpc_call_rate": 'sum by(main) (rate(monad_rpc_execution_duration_seconds_count{{type="total",name="{name}"}}[5m]))',
    "rpc_wait_p50": 'histogram_quantile(0.50, sum by(le) (rate(monad_rpc_execution_duration_seconds_bucket{{type="wait",name="{name}"}}[5m])))',
    "rpc_wait_p95": 'histogram_quantile(0.95, sum by(le) (rate(monad_rpc_execution_duration_seconds_bucket{{type="wait",name="{name}"}}[5m])))',
    "rpc_wait_p99": 'histogram_quantile(0.99, sum by(le) (rate(monad_rpc_execution_duration_seconds_bucket{{type="wait",name="{name}"}}[5m])))',
    "rpc_methods_latency": 'histogram_quantile(0.99, sum by(le,main) (rate(monad_rpc_execution_duration_seconds_bucket{{type="total",name="{name}"}}[5m])))',
    "rpc_http_p99": 'histogram_quantile(0.99, sum by(le) (rate(monad_rpc_request_duration_seconds_bucket{{name="{name}"}}[5m])))',
    # Host — CPU
    "cpu_user": 'sum by(mode) (rate(node_cpu_seconds_total{{mode="user",name="{name}"}}[5m])) / on() group_left count(count by(cpu)(node_cpu_seconds_total{{name="{name}"}}))',
    "cpu_system": 'sum by(mode) (rate(node_cpu_seconds_total{{mode="system",name="{name}"}}[5m])) / on() group_left count(count by(cpu)(node_cpu_seconds_total{{name="{name}"}}))',
    "cpu_iowait": 'sum by(mode) (rate(node_cpu_seconds_total{{mode="iowait",name="{name}"}}[5m])) / on() group_left count(count by(cpu)(node_cpu_seconds_total{{name="{name}"}}))',
    "cpu_softirq": 'sum by(mode) (rate(node_cpu_seconds_total{{mode="softirq",name="{name}"}}[5m])) / on() group_left count(count by(cpu)(node_cpu_seconds_total{{name="{name}"}}))',
    "cpu_nice": 'sum by(mode) (rate(node_cpu_seconds_total{{mode="nice",name="{name}"}}[5m])) / on() group_left count(count by(cpu)(node_cpu_seconds_total{{name="{name}"}}))',
    # Host — Memory
    "memory_used": 'node_memory_MemTotal_bytes{{name="{name}"}} - node_memory_MemAvailable_bytes{{name="{name}"}}',
    "memory_cache": 'node_memory_Cached_bytes{{name="{name}"}} + node_memory_Buffers_bytes{{name="{name}"}}',
    "memory_free": 'node_memory_MemFree_bytes{{name="{name}"}}',
    "memory_usage": '(1 - node_memory_MemAvailable_bytes{{name="{name}"}} / node_memory_MemTotal_bytes{{name="{name}"}}) * 100',
    # Host — Disk
    "disk_read": 'rate(node_disk_read_bytes_total{{device!~"dm-.*|loop.*",name="{name}"}}[5m])',
    "disk_write": 'rate(node_disk_written_bytes_total{{device!~"dm-.*|loop.*",name="{name}"}}[5m])',
    "disk_usage": '(1 - node_filesystem_avail_bytes{{fstype!~"tmpfs|overlay|squashfs|devtmpfs",name="{name}"}} / node_filesystem_size_bytes{{fstype!~"tmpfs|overlay|squashfs|devtmpfs",name="{name}"}}) * 100',
    # Host — Network (filters: loopback, Docker, bridges, K8s CNI)
    "net_recv": 'rate(node_network_receive_bytes_total{{device!~"lo|veth.*|docker.*|br-.*|cali.*|cilium.*|flannel.*",name="{name}"}}[5m])',
    "net_sent": 'rate(node_network_transmit_bytes_total{{device!~"lo|veth.*|docker.*|br-.*|cali.*|cilium.*|flannel.*",name="{name}"}}[5m])',
    # Host — Load (normalized per CPU core)
    "load1": 'node_load1{{name="{name}"}} / scalar(count(node_cpu_seconds_total{{mode="idle",name="{name}"}}))',
    "load5": 'node_load5{{name="{name}"}} / scalar(count(node_cpu_seconds_total{{mode="idle",name="{name}"}}))',
    "load15": 'node_load15{{name="{name}"}} / scalar(count(node_cpu_seconds_total{{mode="idle",name="{name}"}}))',
    # Host — NVMe
    "nvme_temp": 'nvme_temperature_celsius{{name="{name}"}}',
    "nvme_wear": 'nvme_percentage_used_ratio{{name="{name}"}}',
    # TrieDB
    "triedb_fast": 'monad_triedb_fast_used_bytes{{name="{name}"}}',
    "triedb_slow": 'monad_triedb_slow_used_bytes{{name="{name}"}}',
    "triedb_free": 'monad_triedb_free_capacity_bytes{{name="{name}"}}',
}

OVERVIEW_QUERIES = {
    # Scoped to the bft target: with rpc_metrics_port/node_exporter targets a
    # bare name filter would include their `up` and report a false outage.
    "node_status": 'min(up{{name="{name}", job="monad_validators"}})',
    "block_height": 'monad_execution_ledger_block_num{{name="{name}"}}',
    "peers": 'monad_peer_disc_num_peers{{name="{name}"}}',
    "syncing": 'monad_statesync_syncing{{name="{name}"}}',
    "uptime_us": 'monad_total_uptime_us{{name="{name}"}}',
    "upstream_validators": 'monad_peer_disc_num_upstream_validators{{name="{name}"}}',
    "self_stake_bps": 'monad_state_node_state_self_stake_bps{{name="{name}"}}',
    "proposals": 'monad_bft_txpool_create_proposal{{name="{name}"}}',
    "commits": 'monad_state_consensus_events_commit_block{{name="{name}"}}',
    "local_timeouts": 'monad_state_consensus_events_local_timeout{{name="{name}"}}',
}


_RANGE_CONFIG: dict[str, tuple[int, str]] = {
    "1m": (60, "2s"),
    "5m": (300, "5s"),
    "30m": (1800, "15s"),
    "1h": (3600, "30s"),
    "24h": (86400, "60s"),
    "1w": (604800, "300s"),
    "1mo": (2592000, "600s"),
}


def _resolve_range(range_param: str) -> tuple[int, str]:
    """Return (start_seconds_ago, step) for a given range string. Defaults to 1h."""
    return _RANGE_CONFIG.get(range_param, _RANGE_CONFIG["1h"])


_RANGE_CACHE_TTL: dict[str, int] = {
    "1m": 10,
    "5m": 15,
    "30m": 30,
    "1h": 30,
    "24h": 60,
    "1w": 300,
    "1mo": 600,
}


def _range_ttl(range_param: str) -> int:
    """Cache TTL in seconds for a range param. Long ranges cache longer."""
    return _RANGE_CACHE_TTL.get(range_param, 30)


def _step_seconds(step: str) -> int:
    """Parse a Prometheus step string like "600s" into integer seconds."""
    return int(step.rstrip("s")) if step else 1


# OpenTelemetry exporter metadata that changes on node/version upgrades. Series
# that differ only in these labels represent the same logical metric and are
# merged for continuity across upgrades.
_VERSION_LABELS = frozenset({
    "service_version", "service_name", "otel_scope_name",
    "exported_job", "exported_network",
})


def _merge_version_series(results: list[dict]) -> list[dict]:
    """Collapse duplicate series created by node/version upgrades.

    A Monad upgrade (e.g. service_version 0.15.2 -> 0.16.0) makes Prometheus
    create a fresh series under the same validator name while the old one goes
    stale. Merge series that share the same identity (labels minus transient
    version/otel metadata) into one time-sorted series, so charts stay
    continuous across the upgrade instead of showing only the newest version.
    """
    groups: dict[frozenset, dict] = {}
    order: list[frozenset] = []
    for r in results:
        labels = r.get("labels", {})
        identity = frozenset((k, v) for k, v in labels.items() if k not in _VERSION_LABELS)
        if identity not in groups:
            groups[identity] = {"labels": dict(identity), "values": []}
            order.append(identity)
        groups[identity]["values"].extend(r.get("values", []))

    merged = []
    for ident in order:
        by_ts: dict[float, float] = {}
        for ts, v in groups[ident]["values"]:
            by_ts[ts] = v
        merged.append({
            "labels": groups[ident]["labels"],
            "values": sorted(by_ts.items()),
        })
    return merged


class PrometheusClient:
    """Async client for Prometheus HTTP API with caching."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.cache: cachetools.TTLCache = cachetools.TTLCache(maxsize=256, ttl=10)
        # query_range results: key -> (cached_at_epoch, results). TTL varies per range.
        self._range_cache: dict[str, tuple[float, list]] = {}
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # Fail fast when Prometheus is unreachable: the dashboard runs on a
            # 30 s poll, so a hung connect must not keep every chart in the
            # "Waiting for data" state (2026-12-07 incident).
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0, connect=3.0)
            )
        return self._client

    async def query(self, promql: str) -> list[dict]:
        client = await self._get_client()
        cache_key = f"q:{promql}"
        if cache_key in self.cache:
            return self.cache[cache_key]

        try:
            resp = await client.get(
                f"{self.base_url}/api/v1/query",
                params={"query": promql},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, Exception):
            return []

        if data.get("status") != "success":
            return []

        results = []
        for r in data.get("data", {}).get("result", []):
            raw = r["value"][1] if r.get("value") else None
            results.append({
                "labels": r.get("metric", {}),
                "value": _safe_float(raw),
            })
        self.cache[cache_key] = results
        return results

    async def query_range(self, promql: str, range_param: str = "1h") -> list[dict] | None:
        start_seconds, step = _resolve_range(range_param)
        client = await self._get_client()
        now_ts = time.time()
        start_ts = str(now_ts - start_seconds)
        end_ts = str(now_ts)
        # Bucket the cache key by the step so consecutive polls in the same
        # window reuse one Prometheus query (heavy 1w/1mo queries dominate load).
        bucket = int((now_ts - start_seconds) / _step_seconds(step)) * _step_seconds(step)
        cache_key = f"r:{promql}:{bucket}:{step}"
        cached = self._range_cache.get(cache_key)
        ttl = _range_ttl(range_param)
        if cached and now_ts - cached[0] < ttl:
            return cached[1]

        try:
            resp = await client.get(
                f"{self.base_url}/api/v1/query_range",
                params={"query": promql, "start": start_ts, "end": end_ts, "step": step},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, Exception):
            # None = Prometheus could not be queried; [] = queried successfully
            # but the series is empty. The dashboard renders these differently.
            return None

        if data.get("status") != "success":
            return None

        results = []
        for r in data.get("data", {}).get("result", []):
            values = []
            for ts, v in r.get("values", []):
                fv = _safe_float(v)
                if fv is not None:
                    values.append((float(ts), fv))
            results.append({
                "labels": r.get("metric", {}),
                "values": values,
            })
        # A node upgrade (or host change) creates a fresh Prometheus series under
        # the same `name` label (e.g. service_version 0.15.2 -> 0.16.0) while the
        # old series goes stale. Merge version-duplicate series so charts stay
        # continuous, then put the freshest series first (frontend uses series[0]).
        results = _merge_version_series(results)
        results.sort(key=lambda r: (r["values"][-1][0] if r["values"] else 0), reverse=True)
        self._range_cache[cache_key] = (now_ts, results)
        if len(self._range_cache) > 512:
            oldest_key = min(self._range_cache, key=lambda k: self._range_cache[k][0])
            del self._range_cache[oldest_key]
        return results

    async def close(self):
        if self._client and not self._client.is_closed:
            # httpx >= 0.28 exposes aclose(); the old close() alias is gone.
            await self._client.aclose()


def create_app(
    password: str,
    jwt_secret: str,
    prometheus_url: str,
    validators_config: list[dict],
    cookie_secure: str = "auto",
) -> FastAPI:
    app = FastAPI(title="Monad Monitor Dashboard API", docs_url=None, redoc_url=None)
    prom = PrometheusClient(prometheus_url)

    # Per-app state (kept out of module scope so tests and reloads never share it)
    login_failures: deque[float] = deque()
    secure_mode = cookie_secure if cookie_secure in COOKIE_SECURE_MODES else "auto"
    # The validator name is interpolated into a PromQL label matcher, so only the
    # names from the operator's own config are allowed anywhere near a query.
    allowed_validators = {
        str(v["name"])
        for v in (validators_config or [])
        if isinstance(v, dict) and v.get("name")
    }

    @app.middleware("http")
    async def _no_store_api_cache(request: Request, call_next):
        # Dynamic Prometheus-backed data must never be cached by proxies/CDNs,
        # otherwise stale truncated snapshots get served to the browser.
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif response.headers.get("content-type", "").startswith("text/html"):
            # The dashboard page ships the whole UI inline (styles + logic), so
            # an edge cache pinning an old copy would show a release-old design.
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        return response

    def _get_current_user(request: Request) -> dict:
        token = request.cookies.get("jwt")
        if not token:
            auth_header = request.headers.get("authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header[7:]
        if not token:
            raise HTTPException(status_code=401, detail="Not authenticated")
        try:
            decode_token(token, jwt_secret)
            return {"authenticated": True}
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Token expired")
        except jwt.InvalidTokenError:
            raise HTTPException(status_code=401, detail="Invalid token")

    @app.post("/api/auth/login")
    async def login(request: Request, response: Response):
        try:
            body = await request.json()
        except Exception:
            # A malformed body must not reach the (unauthenticated) 500 path and
            # silently skip the failure accounting.
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        pw = body.get("password") if isinstance(body, dict) else None
        if not isinstance(pw, str):
            raise HTTPException(status_code=400, detail="Missing password")

        now = time.time()
        if not verify_password(pw, password):
            login_failures.append(now)
            while login_failures and now - login_failures[0] > LOGIN_FAILURE_WINDOW_SECONDS:
                login_failures.popleft()
            if len(login_failures) > LOGIN_FAILURE_LIMIT:
                retry_after = int(
                    LOGIN_FAILURE_WINDOW_SECONDS - (now - login_failures[0])
                ) + 1
                warning(
                    f"Dashboard login throttled - {len(login_failures)} failed attempts "
                    f"in {LOGIN_FAILURE_WINDOW_SECONDS // 60} min, retry in {retry_after}s"
                )
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed attempts, try again later",
                    headers={"Retry-After": str(retry_after)},
                )
            warning(
                f"Failed dashboard login attempt ({len(login_failures)} in the "
                f"current {LOGIN_FAILURE_WINDOW_SECONDS // 60} min window)"
            )
            raise HTTPException(status_code=401, detail="Invalid password")

        # Correct password: always allowed, and the failure counter is left as it
        # is - a successful login must not hand an attacker a fresh budget.
        token = create_access_token(secret=jwt_secret)
        response.set_cookie(
            "jwt", token,
            httponly=True,
            samesite="strict",
            secure=(
                secure_mode == "always"
                or (secure_mode == "auto" and request_is_https(request))
            ),
            max_age=86400,
            path="/",
        )
        return {"access_token": token, "token_type": "bearer"}

    @app.post("/api/auth/logout")
    async def api_logout(response: Response):
        response.delete_cookie("jwt", path="/")
        return {"status": "ok"}

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}

    @app.get("/api/validators")
    async def get_validators(user: dict = Depends(_get_current_user)):
        result = []
        for v in validators_config:
            result.append({
                "name": v.get("name", ""),
                "network": v.get("network", "testnet"),
                "host": v.get("host", ""),
            })
        return result

    @app.get("/api/overview")
    async def get_overview(user: dict = Depends(_get_current_user)):
        async def validator_metrics(name: str) -> tuple[str, dict]:
            # Run the overview queries concurrently. Sequential awaits made one
            # slow/unreachable Prometheus query delay every other stat *and*
            # blocked the chart requests that wait for this endpoint.
            items = list(OVERVIEW_QUERIES.items())
            results = await asyncio.gather(
                *(prom.query(tpl.format(name=name)) for _, tpl in items)
            )
            return name, {
                key: (query_result[0]["value"] if query_result else None)
                for (key, _), query_result in zip(items, results)
            }

        pairs = await asyncio.gather(
            *(validator_metrics(v.get("name", "")) for v in validators_config)
        )
        return dict(pairs)

    @app.get("/api/metrics/{validator_name}")
    async def get_metrics(validator_name: str, user: dict = Depends(_get_current_user)):
        if validator_name not in allowed_validators:
            raise HTTPException(status_code=404, detail="Unknown validator")
        metrics = {}
        for key, query_tpl in PROMETHEUS_QUERIES.items():
            query = query_tpl.format(name=validator_name)
            results = await prom.query(query)
            if results:
                if len(results) == 1:
                    metrics[key] = results[0]["value"]
                else:
                    metrics[key] = [{"labels": r["labels"], "value": r["value"]} for r in results]
            else:
                metrics[key] = None
        return metrics

    @app.get("/api/chart/{validator_name}/{metric_key}")
    async def get_chart(validator_name: str, metric_key: str, range: str = "1h", user: dict = Depends(_get_current_user)):
        if validator_name not in allowed_validators:
            raise HTTPException(status_code=404, detail="Unknown validator")
        query_tpl = PROMETHEUS_QUERIES.get(metric_key)
        if not query_tpl:
            raise HTTPException(status_code=404, detail=f"Unknown metric: {metric_key}")
        query = query_tpl.format(name=validator_name)
        results = await prom.query_range(query, range_param=range)
        if results is None:
            # Do not disguise a Prometheus outage as "this metric has no data".
            raise HTTPException(status_code=503, detail="Prometheus unavailable")
        return {"metric": metric_key, "validator": validator_name, "series": results}

    @app.get("/")
    async def root():
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/dashboard/")

    static_dir = Path(__file__).parent / "static_dashboard"
    if static_dir.exists():
        from fastapi.staticfiles import StaticFiles
        app.mount("/dashboard", StaticFiles(directory=str(static_dir), html=True), name="dashboard")

    return app


class APIServer:
    """Run FastAPI in a background daemon thread."""

    def __init__(self, prometheus_url: str, password: str, jwt_secret: str, validators_config: list[dict], port: int = 8383, cookie_secure: str = "auto"):
        self.prometheus_url = prometheus_url
        self.password = password
        self.jwt_secret = jwt_secret
        self.validators_config = validators_config
        self.port = port
        self.cookie_secure = cookie_secure
        self._thread: threading.Thread | None = None
        self._loop = None

    def start(self):
        import asyncio
        import uvicorn

        def _run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            app = create_app(
                password=self.password,
                jwt_secret=self.jwt_secret,
                prometheus_url=self.prometheus_url,
                validators_config=self.validators_config,
                cookie_secure=self.cookie_secure,
            )
            config = uvicorn.Config(app, host="0.0.0.0", port=self.port, log_level="warning")
            server = uvicorn.Server(config)
            self._loop.run_until_complete(server.serve())

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()

    def stop(self):
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
