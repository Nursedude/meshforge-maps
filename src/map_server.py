"""
MeshForge Maps - HTTP Map Server

Lightweight HTTP server that serves:
  - The Leaflet.js web map frontend
  - GeoJSON API endpoints for node data
  - Configuration and overlay data endpoints

Follows meshforge patterns: SimpleHTTPRequestHandler, no-cache headers,
CORS support for local development.
"""

import gzip
import hmac
import json
import logging
import os
import platform
import resource
import threading
import time
from dataclasses import dataclass, field
from http.server import HTTPServer, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .collectors.aggregator import DataAggregator
from .collectors.base import heard_epoch, point_in_bboxes, validate_node_id
from .utils.alert_engine import Alert, AlertEngine
from .utils.analytics import HistoricalAnalytics
from .utils.config import (
    NETWORK_COLORS,
    REDACTED_BROKER_KEYS,
    REDACTED_CONFIG_KEYS,
    REDACTION_MASK,
    REGION_PRESETS,
    TILE_PROVIDERS,
    MapsConfig,
)
from .utils.config_drift import ConfigDriftDetector
from .utils.event_bus import Event, EventType, NodeEvent
from .utils.health_scoring import NodeHealthScorer
from .utils.meshtastic_api_proxy import MeshtasticApiProxy
from .utils.node_history import NodeHistoryDB
from .utils.node_state import NodeStateTracker
from .utils.rate_limiter import RateLimiter
from .utils.shared_health_state import SharedHealthStateReader
from .utils.websocket_server import MapWebSocketServer

logger = logging.getLogger(__name__)


_DEVICE_MODEL: Optional[str] = None
_TOTAL_MEMORY_MB: Optional[int] = None


def _cached_device_model() -> str:
    global _DEVICE_MODEL
    if _DEVICE_MODEL is None:
        try:
            with open("/proc/cpuinfo") as fh:
                for line in fh:
                    if line.startswith("Model"):
                        _DEVICE_MODEL = line.split(":", 1)[1].strip()
                        break
        except OSError:
            pass
        if not _DEVICE_MODEL:
            _DEVICE_MODEL = platform.machine() or "unknown"
    return _DEVICE_MODEL


def _cached_total_memory_mb() -> int:
    global _TOTAL_MEMORY_MB
    if _TOTAL_MEMORY_MB is None:
        try:
            with open("/proc/meminfo") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        _TOTAL_MEMORY_MB = int(line.split()[1]) // 1024
                        break
        except OSError:
            pass
        if _TOTAL_MEMORY_MB is None:
            _TOTAL_MEMORY_MB = 0
    return _TOTAL_MEMORY_MB


def _current_load_avg() -> List[float]:
    try:
        return list(os.getloadavg())
    except OSError:
        return [0.0, 0.0, 0.0]


def _safe_query_param(query: Dict[str, List[str]], key: str,
                      default: Optional[str] = None) -> Optional[str]:
    """Safely extract a single query parameter value.

    Returns the first value for the key, or default if missing/empty.
    """
    values = query.get(key)
    if not values:
        return default
    return values[0] if values[0] else default


@dataclass
class MapServerContext:
    """Typed dependency container for MapRequestHandler.

    Replaces the previous pattern of monkey-patching attributes onto the
    stdlib HTTPServer instance with ``# type: ignore[attr-defined]``.
    """

    aggregator: Optional[DataAggregator] = None
    config: Optional[MapsConfig] = None
    web_dir: Optional[str] = None
    start_time: float = field(default_factory=time.time)
    node_history: Optional[NodeHistoryDB] = None
    shared_health: Optional[SharedHealthStateReader] = None
    config_drift: Optional[ConfigDriftDetector] = None
    node_state: Optional[NodeStateTracker] = None
    health_scorer: Optional[NodeHealthScorer] = None
    alert_engine: Optional[AlertEngine] = None
    analytics: Optional[HistoricalAnalytics] = None
    proxy: Optional[MeshtasticApiProxy] = None
    ws_server: Optional[MapWebSocketServer] = None
    api_key: Optional[str] = None
    rate_limiter: Optional[RateLimiter] = None
    enable_hsts: bool = False
    # IPs of trusted reverse proxies. When the direct peer is one of these,
    # the real client IP is taken from X-Forwarded-For (rightmost non-trusted
    # hop). Empty = trust nobody, always use the socket peer (LAN/dev default).
    trusted_proxies: frozenset = frozenset()


class MeshForgeHTTPServer(ThreadingHTTPServer):
    """Threaded HTTPServer subclass with a typed context for dependency injection."""

    def __init__(self, server_address: tuple, handler_class: type,
                 context: Optional[MapServerContext] = None) -> None:
        super().__init__(server_address, handler_class)
        self.context = context or MapServerContext()


def mqtt_live_state(stats: Dict[str, Any]) -> str:
    """connected / disconnected (trying) / stopped, from the subscriber's stats."""
    if not stats["running"]:
        return "stopped"
    return "connected" if stats["connected"] else "disconnected"


class MapRequestHandler(SimpleHTTPRequestHandler):
    """HTTP request handler for MeshForge Maps.

    Dependencies are accessed via the typed ``server.context`` attribute
    on the ``MeshForgeHTTPServer`` instance.
    """

    server: MeshForgeHTTPServer  # type annotation for IDE support

    # HTML file cache: (content_bytes, mtime_ns) — shared across handler instances
    _html_cache: Optional[tuple] = None
    _html_cache_lock = threading.Lock()

    @property
    def _ctx(self) -> MapServerContext:
        return self.server.context

    # Route name -> method name mapping (built once, not per request)
    _ROUTE_TABLE = {
        "": "_serve_map",
        "/index.html": "_serve_map",
        "/api/nodes/geojson": "_serve_geojson",
        "/api/config": "_serve_config",
        "/api/tile-providers": "_serve_tile_providers",
        "/api/sources": "_serve_sources",
        "/api/overlay": "_serve_overlay",
        "/api/topology": "_serve_topology",
        "/api/topology/geojson": "_serve_topology_geojson",
        "/api/status": "_serve_status",
        "/api/health": "_serve_health",
        "/api/hamclock": "_serve_hamclock",
        "/api/core-health": "_serve_core_health",
        "/api/mqtt/stats": "_serve_mqtt_stats",
        "/api/history/nodes": "_serve_tracked_nodes",
        "/api/config-drift": "_serve_config_drift",
        "/api/config-drift/summary": "_serve_config_drift_summary",
        "/api/node-states": "_serve_node_states",
        "/api/node-states/summary": "_serve_node_states_summary",
        "/api/proxy/stats": "_serve_proxy_stats",
        "/api/node-health": "_serve_all_node_health",
        "/api/node-health/summary": "_serve_node_health_summary",
        "/api/perf": "_serve_perf_stats",
        "/api/alerts": "_serve_alerts",
        "/api/alerts/active": "_serve_active_alerts",
        "/api/alerts/rules": "_serve_alert_rules",
        "/api/alerts/summary": "_serve_alert_summary",
        "/api/analytics/growth": "_serve_analytics_growth",
        "/api/analytics/activity": "_serve_analytics_activity",
        "/api/analytics/ranking": "_serve_analytics_ranking",
        "/api/analytics/summary": "_serve_analytics_summary",
        "/api/analytics/alert-trends": "_serve_analytics_alert_trends",
        "/api/export/nodes": "_serve_export_nodes",
        "/api/export/alerts": "_serve_export_alerts",
        "/api/export/analytics/growth": "_serve_export_analytics_growth",
        "/api/export/analytics/activity": "_serve_export_analytics_activity",
        "/api/export/analytics/ranking": "_serve_export_analytics_ranking",
        "/api/weather/alerts": "_serve_weather_alerts",
        "/api/auth/check": "_serve_auth_check",
        "/api/heatmap": "_serve_heatmap",
        "/api/dependencies": "_serve_dependencies",
        "/api/region-presets": "_serve_region_presets",
    }

    # Valid source names for /api/nodes/<source> endpoint
    _VALID_SOURCES = {"meshtastic", "mesh_client", "reticulum", "aredn", "hamclock", "mqtt"}

    #: GET routes that describe THIS DEPLOYMENT rather than the mesh it maps:
    #: a package version inventory to aim at, config-drift history, profiler
    #: internals and slow queries, proxy counters, core service health, and bulk
    #: exports of the whole history DB. These take the same key a write does.
    #:
    #: Everything else in _ROUTE_TABLE stays OPEN on purpose. Node positions,
    #: topology, alerts and analytics are the product, and the radios broadcast
    #: them in clear anyway -- gating them would break the NOC display to hide
    #: data anyone with an SDR already has.
    #:
    #: Gated at the app, not the firewall: this fleet's network boundary is not
    #: stable (AREDN .249 reassignment 2026-09-11; bridge/dual-DHCP 2026-09-12),
    #: so a rule written against today's subnet is a control whose premise
    #: expires. An app check travels with the box.
    _ADMIN_GET_PATHS = frozenset({
        "/api/dependencies",
        "/api/config-drift",
        "/api/config-drift/summary",
        "/api/perf",
        "/api/proxy/stats",
        "/api/core-health",
        "/api/export/nodes",
        "/api/export/alerts",
        "/api/export/analytics/growth",
        "/api/export/analytics/activity",
        "/api/export/analytics/ranking",
    })

    #: The complement. Declared rather than derived so that adding a route to
    #: _ROUTE_TABLE without classifying it FAILS a test (see
    #: TestReadSurfaceTiering::test_every_route_is_classified) instead of
    #: silently defaulting to public -- the closed-enum rule, applied to a
    #: security boundary.
    _PUBLIC_GET_PATHS = frozenset({
        "",
        "/index.html",
        "/api/nodes/geojson",
        "/api/config",
        "/api/tile-providers",
        "/api/sources",
        "/api/overlay",
        "/api/topology",
        "/api/topology/geojson",
        "/api/status",
        "/api/health",
        "/api/hamclock",
        "/api/mqtt/stats",
        "/api/history/nodes",
        "/api/node-states",
        "/api/node-states/summary",
        "/api/node-health",
        "/api/node-health/summary",
        "/api/alerts",
        "/api/alerts/active",
        "/api/alerts/rules",
        "/api/alerts/summary",
        "/api/analytics/growth",
        "/api/analytics/activity",
        "/api/analytics/ranking",
        "/api/analytics/summary",
        "/api/analytics/alert-trends",
        "/api/weather/alerts",
        "/api/auth/check",
        "/api/heatmap",
        "/api/region-presets",
    })

    def _client_ip(self) -> str:
        """Best-effort real client IP for rate-limit and audit logging.

        When the direct peer is a configured trusted proxy, honor
        X-Forwarded-For: walk it right-to-left and return the first hop that
        is NOT itself a trusted proxy (the real client as the proxy saw it).
        XFF is trusted ONLY when the peer is trusted, so a direct client can't
        spoof its way past the limiter by sending the header itself. Without
        this, a TLS-terminating proxy or NAT collapses every client to one IP
        — sharing one rate-limit bucket and masking the audit log."""
        try:
            peer = self.client_address[0]
        except (AttributeError, IndexError, TypeError):
            return "unknown"
        trusted = getattr(self._ctx, "trusted_proxies", frozenset())
        if peer in trusted:
            xff = self.headers.get("X-Forwarded-For", "")
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            for hop in reversed(hops):
                if hop not in trusted:
                    return hop
            if hops:
                return hops[0]
        return peer

    # Liveness endpoint must never be rate-limited (a 429 reads as down to
    # the watchdog). Static assets/pages are exempt too — the limiter exists
    # to protect the expensive /api/* surface from scraping/DoS, not to throttle
    # a normal page load (which, behind NAT, shares one bucket across users).
    _RATE_LIMIT_EXEMPT_PATHS = frozenset({"/api/health"})

    def _rate_limit_applies(self, path: str) -> bool:
        p = path.rstrip("/")
        if p in self._RATE_LIMIT_EXEMPT_PATHS:
            return False
        return p.startswith("/api")

    def _check_rate_limit(self) -> bool:
        """Consume one token; on deny, send 429 + Retry-After and return False."""
        limiter = self._ctx.rate_limiter
        if limiter is None:
            return True
        if not self._rate_limit_applies(urlparse(self.path).path):
            return True
        allowed, retry_after = limiter.allow(self._client_ip())
        if allowed:
            return True
        body = b'{"error": "rate limit exceeded"}'
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return False

    def _check_api_key(self) -> bool:
        """Validate API key if one is configured. Returns True if authorized."""
        api_key = self._ctx.api_key
        if not api_key:
            return True  # No API key configured -- all requests allowed
        provided = self.headers.get("X-MeshForge-Key", "")
        if hmac.compare_digest(provided, api_key):
            return True
        # Audit failed write attempts. Per the no-silent-failure rule across
        # the MeshForge domain, surface every rejected key with its source IP
        # and target path so brute-force attempts are visible in journalctl.
        logger.warning(
            "auth: rejected X-MeshForge-Key from %s for %s %s",
            self._client_ip(), self.command, self.path,
        )
        self._send_json({"error": "Unauthorized"}, 401)
        return False

    def _is_admin(self) -> bool:
        """Check if request has valid admin credentials (no error response)."""
        api_key = self._ctx.api_key
        if not api_key:
            return True
        provided = self.headers.get("X-MeshForge-Key", "")
        return hmac.compare_digest(provided, api_key)

    def _serve_auth_check(self) -> None:
        """Check whether admin auth is required and if the caller is authenticated."""
        has_key = bool(self._ctx.api_key)
        is_admin = self._is_admin()
        self._send_json({
            "admin_required": has_key,
            "authenticated": is_admin,
        })

    def do_GET(self) -> None:
        if not self._check_rate_limit():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        query = parse_qs(parsed.query)
        # Store parsed query on handler for the duration of this request
        # so handlers don't need to re-parse self.path
        self._query = query

        # API key authentication: GET requests are read-only and always allowed.
        # Write operations (POST/PUT) are checked in do_POST().
        # This allows public map access while protecting admin settings.

        method_name = self._ROUTE_TABLE.get(path)
        handler = getattr(self, method_name) if method_name else None
        # Introspective GETs take the admin key. Keyed off the SAME normalised
        # `path` the dispatch above uses, so a spelling that evades this gate
        # evades the route lookup too and lands on the static handler -- the
        # check cannot be walked around by a variant the router still accepts.
        # With no api_key configured _check_api_key() returns True, so a box
        # that never set one behaves exactly as it did before.
        if path in self._ADMIN_GET_PATHS and not self._check_api_key():
            return
        try:
            if handler:
                handler()
            elif path.startswith("/api/nodes/") and path.endswith("/trajectory"):
                # /api/nodes/<node_id>/trajectory
                parts = path.split("/")
                if len(parts) >= 4:
                    node_id = unquote(parts[3])
                    if not validate_node_id(node_id):
                        self._send_json({"error": "Invalid node ID format"}, 400)
                    else:
                        self._serve_trajectory(node_id, query)
                else:
                    self._send_json({"error": "Not found"}, 404)
            elif path.startswith("/api/nodes/") and path.endswith("/health"):
                # /api/nodes/<node_id>/health
                parts = path.split("/")
                if len(parts) >= 4:
                    node_id = unquote(parts[3])
                    if not validate_node_id(node_id):
                        self._send_json({"error": "Invalid node ID format"}, 400)
                    else:
                        self._serve_node_health(node_id)
                else:
                    self._send_json({"error": "Not found"}, 404)
            elif path.startswith("/api/nodes/") and path.endswith("/history"):
                # /api/nodes/<node_id>/history
                parts = path.split("/")
                if len(parts) >= 4:
                    node_id = unquote(parts[3])
                    if not validate_node_id(node_id):
                        self._send_json({"error": "Invalid node ID format"}, 400)
                    else:
                        self._serve_node_history(node_id, query)
                else:
                    self._send_json({"error": "Not found"}, 404)
            elif path.startswith("/api/snapshot/"):
                # /api/snapshot/<timestamp>
                parts = path.split("/")
                if len(parts) >= 3:
                    try:
                        ts = int(parts[-1])
                        self._serve_snapshot(ts)
                    except (ValueError, IndexError):
                        self._send_json({"error": "Invalid timestamp"}, 400)
                else:
                    self._send_json({"error": "Not found"}, 404)
            elif path.startswith("/api/nodes/"):
                # /api/nodes/<source_name>
                source = path.split("/")[-1]
                if source not in self._VALID_SOURCES:
                    self._send_json({"error": "Unknown source"}, 404)
                else:
                    self._serve_source_geojson(source)
            else:
                # Serve static files from web directory
                web_dir = self._ctx.web_dir
                if web_dir:
                    self.directory = web_dir
                super().do_GET()
        except (BrokenPipeError, ConnectionResetError):
            # Client disconnected before response completed -- expected
            pass
        except Exception as e:
            logger.error("Request handler error for %s: %s", self.path, e)
            try:
                self._send_json({"error": "Internal server error"}, 500)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def end_headers(self) -> None:
        """Inject Cache-Control + ETag for static JS/CSS, plus optional HSTS."""
        raw_path = getattr(self, "path", "").split("?")[0]
        if raw_path.endswith((".js", ".css")):
            self.send_header("Cache-Control", "public, max-age=86400")
            # ETag based on file mtime for cache busting on deploys
            try:
                web_dir = getattr(self._ctx, "web_dir", None)
                if web_dir:
                    fpath = Path(web_dir) / raw_path.lstrip("/")
                    mtime = fpath.stat().st_mtime
                    self.send_header("ETag", f'"{int(mtime)}"')
            except (OSError, AttributeError):
                pass
        if getattr(self._ctx, "enable_hsts", False):
            # 6 months, include subdomains. Operator must opt in (default off)
            # because the service speaks plaintext HTTP on the LAN and HSTS
            # would pin browsers to HTTPS even after the cloud session ends.
            self.send_header(
                "Strict-Transport-Security",
                "max-age=15552000; includeSubDomains",
            )
        super().end_headers()

    def _get_cors_origin(self) -> Optional[str]:
        """Get configured CORS origin, or None for same-origin (no CORS headers)."""
        config = self._ctx.config
        if config:
            return config.get("cors_allowed_origin")
        return None

    def do_OPTIONS(self) -> None:
        """Handle CORS preflight requests."""
        cors_origin = self._get_cors_origin()
        self.send_response(204)
        if cors_origin:
            self.send_header("Access-Control-Allow-Origin", cors_origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Accept, X-MeshForge-Key")
            self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_POST(self) -> None:
        """Handle POST requests (config update, backup creation)."""
        if not self._check_rate_limit():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if not self._check_api_key():
            return

        if path == "/api/config":
            self._handle_config_update()
        elif path == "/api/backup/create":
            self._handle_backup_create()
        else:
            self._send_json({"error": "Not found"}, 404)

    def _read_json_body(self, max_size: int = 16384) -> Optional[Any]:
        """Read and parse a JSON request body. Returns None on error."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid Content-Length"}, 400)
            return None
        if length <= 0 or length > max_size:
            self._send_json({"error": "Invalid request body size"}, 400)
            return None
        try:
            body = self.rfile.read(length)
            return json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self._send_json({"error": f"Invalid JSON: {e}"}, 400)
            return None

    def _handle_config_update(self) -> None:
        """Update configuration settings (MQTT, sources, etc.)."""
        config = self._ctx.config
        if not config:
            self._send_json({"error": "Config not available"}, 503)
            return

        data = self._read_json_body()
        if data is None:
            return
        if not isinstance(data, dict):
            self._send_json({"error": "Request body must be a JSON object"}, 400)
            return

        validated, errors = config.validate_update(data)
        if errors:
            self._send_json({"error": "Validation failed", "details": errors}, 400)
            return
        if not validated:
            self._send_json({"error": "No valid settings provided"}, 400)
            return

        # Cascade region preset values into config (always override when preset selected)
        preset_key = validated.get("region_preset")
        if preset_key and preset_key in REGION_PRESETS:
            preset = REGION_PRESETS[preset_key]
            for k in ("map_center_lat", "map_center_lon", "map_default_zoom", "mqtt_topic"):
                validated[k] = preset[k]

        # Check if MQTT settings are changing
        mqtt_keys = {"mqtt_broker", "mqtt_port", "mqtt_topic",
                     "mqtt_username", "mqtt_password", "mqtt_use_tls"}
        mqtt_changed = any(k in validated for k in mqtt_keys)

        config.update(validated)
        config.save()

        # Restart MQTT subscriber if broker settings changed
        if mqtt_changed:
            aggregator = self._ctx.aggregator
            if aggregator:
                aggregator.restart_mqtt(config.to_dict())

        # Return updated config. Same helper as the GET: this payload is
        # cached into the browser's localStorage by the admin UI, so it must
        # mask nested broker credentials too.
        self._send_json(
            {"status": "saved", "config": self._redacted_config(config.to_dict())}
        )

    def _handle_backup_create(self) -> None:
        """Create a SQLite backup of the node history database."""
        from .utils.paths import get_data_dir as _get_data_dir

        history = self._ctx.node_history
        if not history:
            self._send_json({"error": "Node history not available"}, 503)
            return

        backup_dir = _get_data_dir() / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        ts = int(time.time())
        backup_path = backup_dir / f"node_history_{ts}.db"

        ok = history.create_backup(backup_path)
        if not ok:
            self._send_json({"error": "Backup failed"}, 500)
            return

        # Rotate: keep only the 5 most recent backups
        backups = sorted(backup_dir.glob("node_history_*.db"), reverse=True)
        for old_backup in backups[5:]:
            try:
                old_backup.unlink()
            except OSError:
                pass

        self._send_json({
            "status": "ok",
            "backup_path": str(backup_path),
            "timestamp": ts,
        })

    def _serve_map(self) -> None:
        """Serve the main map HTML page (cached in memory, reloads on file change)."""
        map_path = self._find_map_file()
        if not map_path or not map_path.exists():
            self.send_error(404, "Map file not found")
            return

        # Cache HTML in memory; reload only when file mtime changes
        mtime = map_path.stat().st_mtime_ns
        with MapRequestHandler._html_cache_lock:
            cached = MapRequestHandler._html_cache
            if cached and cached[1] == mtime:
                content = cached[0]
            else:
                with open(map_path, "rb") as f:
                    content = f.read()
                MapRequestHandler._html_cache = (content, mtime)

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://unpkg.com https://cdnjs.cloudflare.com; "
            "style-src 'self' 'unsafe-inline' https://unpkg.com https://cdnjs.cloudflare.com; "
            "img-src 'self' https://*.basemaps.cartocdn.com "
            "https://tile.openstreetmap.org https://tile.opentopomap.org "
            "https://server.arcgisonline.com https://tiles.stadiamaps.com data:; "
            "connect-src 'self' ws:",
        )
        self.end_headers()
        self.wfile.write(content)

    def _serve_geojson(self) -> None:
        """Serve aggregated GeoJSON from all enabled sources."""
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"error": "Aggregator not initialized"}, 503)
            return
        data = aggregator.get_cached_result()
        if data is None:
            data = {"type": "FeatureCollection", "features": [],
                    "properties": {"source": "aggregated", "total_nodes": 0,
                                   "collecting": True}}
            self._send_json(data)
            return

        # Apply bbox filter: ?bbox=s,w,n,e or multi-bbox ?bbox=s,w,n,e;s,w,n,e
        bbox_str = _safe_query_param(self._query, "bbox")
        if bbox_str:
            try:
                bboxes = []
                for part in bbox_str.split(";"):
                    coords = [float(x) for x in part.split(",")]
                    if len(coords) == 4:
                        bboxes.append(coords)
                if bboxes:
                    filtered = []
                    for f in data.get("features", []):
                        gc = f.get("geometry", {}).get("coordinates", [])
                        if len(gc) < 2:
                            continue
                        if point_in_bboxes(gc[1], gc[0], bboxes):
                            filtered.append(f)
                    data = dict(data)
                    data["features"] = filtered
                    props = dict(data.get("properties", {}))
                    props["total_nodes"] = len(filtered)
                    props["bbox_filtered"] = True
                    data["properties"] = props
            except (ValueError, TypeError):
                pass
            # bbox-filtered responses can't use pre-serialized cache
            self._send_json(data)
            return

        # Use pre-serialized JSON+gzip cache (avoids json.dumps + gzip per request)
        cached = aggregator.get_cached_json()
        if cached:
            json_bytes, gzip_bytes, etag = cached
            # ETag conditional: return 304 if client has current version
            if_none_match = self.headers.get("If-None-Match")
            if if_none_match and if_none_match.strip('" ') == etag:
                self.send_response(304)
                self.send_header("ETag", f'"{etag}"')
                self.end_headers()
                return
            use_gzip = "gzip" in self.headers.get("Accept-Encoding", "")
            body = gzip_bytes if use_gzip else json_bytes
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", f'"{etag}"')
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            cors_origin = self._get_cors_origin()
            if cors_origin:
                self.send_header("Access-Control-Allow-Origin", cors_origin)
            self.end_headers()
            self.wfile.write(body)
            return

        self._send_json(data)

    def _serve_source_geojson(self, source: str) -> None:
        """Serve GeoJSON from a single source."""
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"error": "Aggregator not initialized"}, 503)
            return
        data = aggregator.collect_source(source)
        self._send_json(data)

    # mqtt_username added 2026-07-05 (QA maps audit): it identifies the
    # operator's broker account and was exposed on the unauthenticated
    # /api/config for public deployments.
    #: Bound to the SSOT in utils.config -- NOT a second copy. validate_update
    #: must refuse exactly the mask this writes, so the two cannot drift.
    _REDACTED_CONFIG_KEYS = REDACTED_CONFIG_KEYS

    #: Credential keys INSIDE each ``mqtt_brokers`` entry. _REDACTED_CONFIG_KEYS
    #: is a denylist of TOP-LEVEL scalars and so never saw these: they live one
    #: level down, inside the list (DEFAULT_CONFIG documents the entry shape as
    #: ``{"broker", "port", "topic", "username", "password", "use_tls", "label"}``).
    #: A populated mqtt_brokers therefore served broker credentials in clear on
    #: the unauthenticated GET. Empty on all fleet boxes when found 2026-09-19,
    #: so this was latent, not live -- one operator edit away from live.
    _BROKER_SECRET_KEYS = REDACTED_BROKER_KEYS

    #: The ONLY config keys served to a caller without the admin key.
    #:
    #: An ALLOWLIST on purpose. The redaction above is a denylist, and this one
    #: endpoint has now been patched field-by-field three times -- mqtt_username
    #: (2026-07-05 QA audit, comment above), db_path basename on /api/status,
    #: and mqtt_brokers + mesh_client_path here -- because a denylist defaults
    #: every NEW key to exposed. An allowlist defaults it to hidden, so the next
    #: key added to DEFAULT_CONFIG is private until someone decides otherwise.
    #:
    #: Derived from the consumer, not from taste: these are exactly the keys
    #: loadConfig() reads in web/js/meshforge-maps.js before any auth exists.
    #: Shrinking this set breaks first paint; grep that function before editing.
    _PUBLIC_CONFIG_KEYS = frozenset({
        "map_center_lat",
        "map_center_lon",
        "map_default_zoom",
        "default_tile_provider",
        "region_preset",
        # Injected below: static tables and the live WS port, not settings keys.
        "region_presets",
        "network_colors",
        "ws_port",
    })

    @classmethod
    def _redacted_config(cls, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Return a copy with every credential masked, nested ones included.

        One copy on purpose. ``_serve_config`` and ``_handle_config_update``
        both hand config back to a caller, and the POST response is cached into
        the browser's localStorage by the admin UI -- so a redaction that fixed
        only the GET would still write broker passwords to disk on every
        machine the operator ever opened Settings from. Two independent loops
        drift, and the one that drifts is the one nobody re-reads.
        """
        out = dict(cfg)
        for key in cls._REDACTED_CONFIG_KEYS:
            if out.get(key) is not None:
                out[key] = REDACTION_MASK
        brokers = out.get("mqtt_brokers")
        if isinstance(brokers, list):
            masked = []
            for entry in brokers:
                if not isinstance(entry, dict):
                    masked.append(entry)
                    continue
                safe = dict(entry)
                for key in cls._BROKER_SECRET_KEYS:
                    if safe.get(key) is not None:
                        safe[key] = REDACTION_MASK
                masked.append(safe)
            out["mqtt_brokers"] = masked
        return out

    def _serve_config(self) -> None:
        """Serve config: full (redacted) to admin, display projection to others."""
        config = self._ctx.config
        if not config:
            self._send_json({})
            return
        cfg = self._redacted_config(config.to_dict())
        cfg["network_colors"] = NETWORK_COLORS
        cfg["region_presets"] = REGION_PRESETS
        # Include WebSocket port so frontend can connect
        ws_server = self._ctx.ws_server
        if ws_server:
            cfg["ws_port"] = ws_server.port
        # This endpoint cannot be gated outright: the map fetches it with no
        # credentials at first paint (loadConfig()), so a 401 here is a blank
        # map. It is PROJECTED instead -- the display keys for everyone, the
        # deployment's own description for the key holder.
        if not self._is_admin():
            cfg = {k: v for k, v in cfg.items() if k in self._PUBLIC_CONFIG_KEYS}
        self._send_json(cfg)

    def _serve_tile_providers(self) -> None:
        """Serve available tile provider definitions."""
        self._send_json(TILE_PROVIDERS)

    def _serve_sources(self) -> None:
        """Serve list of enabled data sources."""
        config = self._ctx.config
        if not config:
            self._send_json({"sources": []})
            return
        self._send_json({
            "sources": config.get_enabled_sources(),
            "network_colors": NETWORK_COLORS,
        })

    def _serve_region_presets(self) -> None:
        """Serve available region preset definitions."""
        self._send_json(REGION_PRESETS)

    def _serve_overlay(self) -> None:
        """Serve overlay data (space weather, terminator).

        Uses cached overlay from the last collect_all() to avoid a
        redundant heavy aggregation call on every overlay request.
        """
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({})
            return
        overlay = aggregator.get_cached_overlay()
        self._send_json(overlay)

    def _serve_topology(self) -> None:
        """Serve topology link data for D3.js force graph."""
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"links": []})
            return
        links = aggregator.get_topology_links()
        self._send_json({"links": links, "link_count": len(links)})

    def _serve_hamclock(self) -> None:
        """Serve HamClock-specific data (propagation, bands, DE/DX, spots).

        Returns all available HamClock data from the collector directly,
        using cached data if fresh.
        """
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"error": "Aggregator not initialized"}, 503)
            return
        hamclock_collector = aggregator.get_collector("hamclock")
        if not hamclock_collector:
            self._send_json({"error": "HamClock source not enabled", "available": False}, 404)
            return
        data = hamclock_collector.get_hamclock_data()
        self._send_json(data)

    def _serve_topology_geojson(self) -> None:
        """Serve topology as GeoJSON FeatureCollection with SNR-colored edges.

        Each link is a GeoJSON LineString Feature with properties including
        SNR value, quality tier label, and hex color for direct rendering.
        """
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"type": "FeatureCollection", "features": []})
            return
        self._send_json(aggregator.get_topology_geojson())

    def _serve_trajectory(self, node_id: str, query: Dict) -> None:
        """Serve node trajectory as GeoJSON LineString."""
        history = self._ctx.node_history
        if not history:
            self._send_json({"error": "Node history not available"}, 503)
            return

        since_str = _safe_query_param(query, "since")
        until_str = _safe_query_param(query, "until")
        try:
            since = int(since_str) if since_str else None
            until = int(until_str) if until_str else None
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid since/until parameter"}, 400)
            return

        data = history.get_trajectory_geojson(node_id, since=since, until=until)
        self._send_json(data)

    def _serve_node_history(self, node_id: str, query: Dict) -> None:
        """Serve node observation history as JSON list."""
        history = self._ctx.node_history
        if not history:
            self._send_json({"error": "Node history not available"}, 503)
            return

        since_str = _safe_query_param(query, "since")
        limit_str = _safe_query_param(query, "limit", "100")
        try:
            since = int(since_str) if since_str else None
            limit = int(limit_str) if limit_str else 100
            limit = max(1, min(limit, 10000))  # Clamp to reasonable range
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid since/limit parameter"}, 400)
            return

        observations = history.get_node_history(node_id, since=since, limit=limit)
        self._send_json({
            "node_id": node_id,
            "observations": observations,
            "count": len(observations),
        })

    def _serve_snapshot(self, timestamp: int) -> None:
        """Serve historical network snapshot at a point in time."""
        history = self._ctx.node_history
        if not history:
            self._send_json({"error": "Node history not available"}, 503)
            return
        self._send_json(history.get_snapshot(timestamp))

    def _serve_tracked_nodes(self) -> None:
        """Serve list of all tracked nodes with observation counts."""
        history = self._ctx.node_history
        if not history:
            self._send_json({"error": "Node history not available"}, 503)
            return
        nodes = history.get_tracked_nodes()
        self._send_json({
            "nodes": nodes,
            "total_nodes": len(nodes),
            "total_observations": history.observation_count,
        })

    def _serve_core_health(self) -> None:
        """Serve MeshForge core shared health state.

        Reads the cross-process health database written by MeshForge core
        (gateway bridge status, service states, latency percentiles).
        Returns empty/unavailable when core is not running.
        """
        reader = self._ctx.shared_health
        if not reader:
            self._send_json({"available": False, "services": []})
            return
        # Attempt refresh if not available (core may have started since maps)
        if not reader.available:
            reader.refresh()
        self._send_json(reader.get_summary())

    def _serve_mqtt_stats(self) -> None:
        """Serve MQTT subscriber statistics (upstream: monitoring integration).

        Returns broker connection state, message counts, and node store stats.
        """
        aggregator = self._ctx.aggregator
        if not aggregator or not aggregator.mqtt_subscriber:
            self._send_json({"available": False, "status": "not_configured"})
            return
        self._send_json(aggregator.mqtt_subscriber.get_stats())

    def _serve_health(self) -> None:
        """Serve composite health score (0-100) with per-source breakdown.

        Scoring factors:
        - Data freshness: 50 points (full if <cache_ttl, degrades to 0 at 3x TTL)
        - Source availability: 50 points (proportional to sources with data)
        """
        aggregator = self._ctx.aggregator
        config = self._ctx.config

        if not aggregator:
            self._send_json({
                "score": 0,
                "status": "offline",
                "components": {},
            })
            return

        cache_ttl = (config.get("cache_ttl_minutes", 15) if config else 15) * 60

        # Freshness score (0-50): how recent is the data?
        freshness_score = 0.0
        data_age = aggregator.last_collect_age_seconds
        if data_age is not None:
            if data_age <= cache_ttl:
                freshness_score = 50.0
            elif data_age <= cache_ttl * 3:
                freshness_score = 50.0 * (1.0 - (data_age - cache_ttl) / (cache_ttl * 2))
            # else: 0

        # Source availability score (0-50): how many sources returned data?
        source_score = 0.0
        source_counts = aggregator.last_collect_counts
        enabled_count = aggregator.enabled_collector_count
        if enabled_count > 0:
            sources_with_data = sum(1 for c in source_counts.values() if c > 0)
            source_score = 50.0 * (sources_with_data / enabled_count)

        # Surface the most recent disk-fatal write error from the history DB
        # so an out-of-space backlog doesn't sit invisibly behind a green
        # score. Penalty is large enough to drop status at least one tier
        # when a write is actively failing.
        write_error_state = (
            self._ctx.node_history.write_error_state()
            if self._ctx.node_history else
            {"last_write_error_at": None, "last_write_error_msg": None}
        )
        write_error_penalty = 25 if write_error_state["last_write_error_at"] else 0

        total_score = int(freshness_score + source_score) - write_error_penalty
        total_score = max(0, min(100, total_score))

        # Map score to status string
        if total_score >= 80:
            status = "healthy"
        elif total_score >= 60:
            status = "fair"
        elif total_score >= 30:
            status = "degraded"
        else:
            status = "critical"

        self._send_json({
            "score": total_score,
            "status": status,
            "components": {
                "freshness": {"score": round(freshness_score, 1), "max": 50},
                "sources": {"score": round(source_score, 1), "max": 50},
            },
            "data_age_seconds": int(data_age) if data_age is not None else None,
            "sources_reporting": source_counts,
            "node_history_write_error_at": write_error_state["last_write_error_at"],
            "node_history_write_error_msg": write_error_state["last_write_error_msg"],
        })

    def _serve_config_drift(self) -> None:
        """Serve config drift events, optionally filtered by severity/since."""
        detector = self._ctx.config_drift
        if not detector:
            self._send_json({"error": "Config drift detection not available"}, 503)
            return
        query = self._query
        severity = _safe_query_param(query, "severity")
        since_str = _safe_query_param(query, "since")
        since = float(since_str) if since_str else None
        drifts = detector.get_all_drifts(since=since, severity=severity)
        self._send_json({"drifts": drifts, "total": len(drifts)})

    def _serve_config_drift_summary(self) -> None:
        """Serve config drift summary."""
        detector = self._ctx.config_drift
        if not detector:
            self._send_json({"error": "Config drift detection not available"}, 503)
            return
        self._send_json(detector.get_summary())

    def _serve_node_states(self) -> None:
        """Serve all node connectivity states."""
        tracker = self._ctx.node_state
        if not tracker:
            self._send_json({"error": "Node state tracking not available"}, 503)
            return
        self._send_json({
            "states": tracker.get_all_states(),
            "summary": tracker.get_summary(),
        })

    def _serve_node_states_summary(self) -> None:
        """Serve node state summary (counts by state)."""
        tracker = self._ctx.node_state
        if not tracker:
            self._send_json({"error": "Node state tracking not available"}, 503)
            return
        self._send_json(tracker.get_summary())

    def _serve_proxy_stats(self) -> None:
        """Serve Meshtastic API proxy statistics."""
        proxy = self._ctx.proxy
        if not proxy:
            self._send_json({"available": False, "status": "not_configured"})
            return
        self._send_json(proxy.stats)

    def _serve_node_health(self, node_id: str) -> None:
        """Serve health score for a single node."""
        scorer = self._ctx.health_scorer
        if not scorer:
            self._send_json({"error": "Health scoring not available"}, 503)
            return

        # Try cached score first
        cached = scorer.get_node_score(node_id)
        if cached:
            self._send_json(cached)
            return

        # Score on demand from cached GeoJSON data
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"error": "No data available"}, 503)
            return

        data = aggregator.get_cached_result()
        if not data:
            self._send_json({"error": "Data not yet available"}, 503)
            return
        features = data.get("features", [])
        for f in features:
            props = f.get("properties", {})
            if props.get("id") == node_id:
                tracker = self._ctx.node_state
                conn_state = None
                if tracker:
                    state = tracker.get_node_state(node_id)
                    conn_state = state.value if state else None
                result = scorer.score_node(node_id, props, conn_state)
                self._send_json(result.to_dict())
                return

        self._send_json({"error": "Node not found"}, 404)

    def _serve_all_node_health(self) -> None:
        """Serve health scores for all nodes."""
        scorer = self._ctx.health_scorer
        if not scorer:
            self._send_json({"error": "Health scoring not available"}, 503)
            return

        # Score all current nodes from cached data
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"error": "No data available"}, 503)
            return

        data = aggregator.get_cached_result()
        if not data:
            self._send_json({"error": "Data not yet available"}, 503)
            return
        features = data.get("features", [])
        tracker = self._ctx.node_state

        results = []
        for f in features:
            props = f.get("properties", {})
            node_id = props.get("id")
            if not node_id:
                continue
            conn_state = None
            if tracker:
                state = tracker.get_node_state(node_id)
                conn_state = state.value if state else None
            result = scorer.score_node(node_id, props, conn_state)
            results.append(result.to_dict())

        self._send_json({
            "nodes": results,
            "count": len(results),
        })

    def _serve_node_health_summary(self) -> None:
        """Serve health score summary statistics."""
        scorer = self._ctx.health_scorer
        if not scorer:
            self._send_json({"error": "Health scoring not available"}, 503)
            return
        self._send_json(scorer.get_summary())

    def _serve_perf_stats(self) -> None:
        """Serve performance profiling statistics."""
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"error": "Aggregator not available"}, 503)
            return
        stats = aggregator.perf_monitor.get_stats()
        if self._ctx.analytics:
            stats["slow_queries"] = self._ctx.analytics.get_slow_queries()
        self._send_json(stats)

    def _serve_alerts(self) -> None:
        """Serve alert history with optional filters."""
        engine = self._ctx.alert_engine
        if not engine:
            self._send_json({"error": "Alert engine not available"}, 503)
            return
        query = self._query
        try:
            limit = int(_safe_query_param(query, "limit", "50") or "50")
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid limit parameter"}, 400)
            return
        severity = _safe_query_param(query, "severity")
        node_id = _safe_query_param(query, "node_id")
        self._send_json({
            "alerts": engine.get_alert_history(
                limit=limit, severity=severity, node_id=node_id,
            ),
        })

    def _serve_active_alerts(self) -> None:
        """Serve currently active (unacknowledged) alerts."""
        engine = self._ctx.alert_engine
        if not engine:
            self._send_json({"error": "Alert engine not available"}, 503)
            return
        self._send_json({"alerts": engine.get_active_alerts()})

    def _serve_alert_rules(self) -> None:
        """Serve configured alert rules."""
        engine = self._ctx.alert_engine
        if not engine:
            self._send_json({"error": "Alert engine not available"}, 503)
            return
        self._send_json({"rules": engine.list_rules()})

    def _serve_alert_summary(self) -> None:
        """Serve alert summary statistics."""
        engine = self._ctx.alert_engine
        if not engine:
            self._send_json({"error": "Alert engine not available"}, 503)
            return
        self._send_json(engine.get_summary())

    # ------------------------------------------------------------------
    # Analytics endpoints
    # ------------------------------------------------------------------

    def _serve_analytics_growth(self) -> None:
        """Serve network growth time-series (unique nodes per bucket)."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        query = self._query
        since = _safe_query_param(query, "since")
        until = _safe_query_param(query, "until")
        bucket = _safe_query_param(query, "bucket", "3600")
        try:
            since_ts = int(since) if since else None
            until_ts = int(until) if until else None
            bucket_s = int(bucket) if bucket else 3600
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid query parameters"}, 400)
            return
        self._send_json(analytics.network_growth(
            since=since_ts, until=until_ts, bucket_seconds=bucket_s,
        ))

    def _serve_analytics_activity(self) -> None:
        """Serve activity heatmap (observations by hour of day)."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        query = self._query
        since = _safe_query_param(query, "since")
        until = _safe_query_param(query, "until")
        try:
            since_ts = int(since) if since else None
            until_ts = int(until) if until else None
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid query parameters"}, 400)
            return
        self._send_json(analytics.activity_heatmap(
            since=since_ts, until=until_ts,
        ))

    def _serve_analytics_ranking(self) -> None:
        """Serve node activity ranking (most active nodes)."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        query = self._query
        since = _safe_query_param(query, "since")
        limit_str = _safe_query_param(query, "limit", "50")
        try:
            since_ts = int(since) if since else None
            limit = max(1, min(int(limit_str) if limit_str else 50, 200))
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid query parameters"}, 400)
            return
        self._send_json(analytics.node_activity_ranking(
            since=since_ts, limit=limit,
        ))

    def _serve_analytics_summary(self) -> None:
        """Serve high-level network analytics summary."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        query = self._query
        since = _safe_query_param(query, "since")
        try:
            since_ts = int(since) if since else None
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid query parameters"}, 400)
            return
        self._send_json(analytics.network_summary(since=since_ts))

    def _serve_analytics_alert_trends(self) -> None:
        """Serve alert trend aggregation (alerts per time bucket)."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        query = self._query
        bucket = _safe_query_param(query, "bucket", "3600")
        try:
            bucket_s = int(bucket) if bucket else 3600
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid query parameters"}, 400)
            return
        self._send_json(analytics.alert_trends(bucket_seconds=bucket_s))

    # ------------------------------------------------------------------
    # CSV/JSON Export endpoints
    # ------------------------------------------------------------------

    def _send_csv(self, rows: List[List[str]], filename: str) -> None:
        """Send a CSV response with Content-Disposition for download."""
        import csv
        import io
        buf = io.StringIO()
        writer = csv.writer(buf)
        for row in rows:
            writer.writerow(row)
        body = buf.getvalue().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{filename}"',
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        cors_origin = self._get_cors_origin()
        if cors_origin:
            self.send_header("Access-Control-Allow-Origin", cors_origin)
        self.end_headers()
        self.wfile.write(body)

    def _serve_export_nodes(self) -> None:
        """Export node history as CSV."""
        history = self._ctx.node_history
        if not history:
            self._send_json({"error": "Node history not available"}, 503)
            return
        query = self._query
        fmt = _safe_query_param(query, "format", "csv")
        try:
            limit = max(1, min(int(_safe_query_param(query, "limit", "5000") or "5000"), 50000))
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid limit parameter"}, 400)
            return

        nodes = history.get_tracked_nodes()
        if fmt == "json":
            self._send_json({
                "nodes": nodes,
                "total": len(nodes),
                "observation_count": history.observation_count,
            })
            return

        rows: List[List[str]] = [["node_id", "observation_count", "first_seen", "last_seen", "network"]]
        for n in nodes[:limit]:
            rows.append([
                n.get("node_id", ""),
                str(n.get("observation_count", 0)),
                str(n.get("first_seen", "")),
                str(n.get("last_seen", "")),
                n.get("network", ""),
            ])
        self._send_csv(rows, "meshforge_nodes.csv")

    def _serve_export_alerts(self) -> None:
        """Export alert history as CSV."""
        engine = self._ctx.alert_engine
        if not engine:
            self._send_json({"error": "Alert engine not available"}, 503)
            return
        query = self._query
        fmt = _safe_query_param(query, "format", "csv")
        try:
            limit = max(1, min(int(_safe_query_param(query, "limit", "500") or "500"), 5000))
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid limit parameter"}, 400)
            return

        alerts = engine.get_alert_history(limit=limit)
        if fmt == "json":
            self._send_json({"alerts": alerts, "count": len(alerts)})
            return

        rows: List[List[str]] = [["timestamp", "alert_type", "severity", "node_id", "message"]]
        for a in alerts:
            rows.append([
                str(a.get("timestamp", "")),
                a.get("alert_type", ""),
                a.get("severity", ""),
                a.get("node_id", ""),
                a.get("message", ""),
            ])
        self._send_csv(rows, "meshforge_alerts.csv")

    def _serve_export_analytics_growth(self) -> None:
        """Export network growth data as CSV."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        data = analytics.network_growth()
        buckets = data.get("buckets", [])
        rows: List[List[str]] = [["timestamp", "unique_nodes", "observations"]]
        for b in buckets:
            rows.append([str(b["timestamp"]), str(b["unique_nodes"]), str(b["observations"])])
        self._send_csv(rows, "meshforge_growth.csv")

    def _serve_export_analytics_activity(self) -> None:
        """Export activity heatmap data as CSV."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        data = analytics.activity_heatmap()
        hours = data.get("hours", [])
        rows: List[List[str]] = [["hour", "observation_count"]]
        for h in range(len(hours)):
            rows.append([str(h), str(hours[h])])
        self._send_csv(rows, "meshforge_activity.csv")

    def _serve_export_analytics_ranking(self) -> None:
        """Export node ranking data as CSV."""
        analytics = self._ctx.analytics
        if not analytics:
            self._send_json({"error": "Analytics not available"}, 503)
            return
        data = analytics.node_activity_ranking()
        nodes = data.get("nodes", [])
        rows: List[List[str]] = [["rank", "node_id", "network", "observation_count", "active_seconds"]]
        for i, n in enumerate(nodes):
            rows.append([
                str(i + 1), n.get("node_id", ""), n.get("network", ""),
                str(n.get("observation_count", 0)), str(n.get("active_seconds", 0)),
            ])
        self._send_csv(rows, "meshforge_ranking.csv")

    # ------------------------------------------------------------------
    # Weather alert endpoints
    # ------------------------------------------------------------------

    def _serve_weather_alerts(self) -> None:
        """Serve NOAA weather alerts as GeoJSON FeatureCollection.

        Returns polygon features for rendering as map overlays, with
        severity color-coding and alert metadata.
        """
        aggregator = self._ctx.aggregator
        if not aggregator:
            self._send_json({"error": "Aggregator not initialized"}, 503)
            return
        collector = aggregator.get_collector("noaa_alerts")
        if not collector:
            self._send_json(
                {"error": "NOAA alerts not enabled", "available": False}, 404
            )
            return
        data = collector.collect()
        self._send_json(data)

    def _serve_heatmap(self) -> None:
        """Serve node density data for coverage heatmap overlay.

        Returns a JSON object with a ``points`` array of ``[lat, lon, intensity]``
        triples derived from historical observation density.  Intensity values
        are normalized to 0-1 so the frontend can feed them directly into
        Leaflet.heat.

        Query parameters:
          since  - Unix timestamp lower bound
          until  - Unix timestamp upper bound
          precision - Decimal rounding (2-6, default 4)
          network - Filter to a single network name
        """
        history = self._ctx.node_history
        if not history:
            self._send_json({"error": "Node history not available"}, 503)
            return

        query = self._query
        since_str = _safe_query_param(query, "since")
        until_str = _safe_query_param(query, "until")
        precision_str = _safe_query_param(query, "precision", "4")
        network = _safe_query_param(query, "network")

        try:
            since = int(since_str) if since_str else None
            until = int(until_str) if until_str else None
            precision = int(precision_str) if precision_str else 4
            precision = max(2, min(precision, 6))
        except (ValueError, TypeError):
            self._send_json({"error": "Invalid query parameters"}, 400)
            return

        raw = history.get_density_points(
            since=since, until=until, precision=precision, network=network,
        )

        # Apply bbox filter (supports multi-bbox with ; separator)
        bbox_str = _safe_query_param(query, "bbox")
        if bbox_str:
            try:
                bboxes = []
                for part in bbox_str.split(";"):
                    coords = [float(x) for x in part.split(",")]
                    if len(coords) == 4:
                        bboxes.append(coords)
                if bboxes:
                    raw = [(lat, lon, c) for lat, lon, c in raw
                           if any(s <= lat <= n and w <= lon <= e
                                  for s, w, n, e in bboxes)]
            except (ValueError, TypeError):
                pass

        # Normalize intensity to 0-1 range for Leaflet.heat
        max_count = max(raw[0][2], 1) if raw else 1
        points = [[lat, lon, count / max_count] for lat, lon, count in raw]

        self._send_json({
            "points": points,
            "cell_count": len(points),
            "max_observations": max_count,
            "precision": precision,
        })

    def _serve_status(self) -> None:
        """Serve server health status with uptime, data age, and node store stats."""
        aggregator = self._ctx.aggregator
        config = self._ctx.config
        mqtt_status = "unavailable"
        mqtt_nodes = 0
        if aggregator and aggregator.mqtt_subscriber:
            mqtt_stats = aggregator.mqtt_subscriber.get_stats()
            mqtt_status = mqtt_live_state(mqtt_stats)
            mqtt_nodes = mqtt_stats["node_count"]

        start_time = self._ctx.start_time
        uptime = int(time.time() - start_time) if start_time else None

        # Data age and staleness indicators (upstream improvement)
        data_age = None
        data_stale = False
        source_counts = {}
        if aggregator:
            data_age = aggregator.last_collect_age_seconds
            if data_age is not None:
                data_age = int(data_age)
                # Data older than 2x cache TTL is considered stale
                cache_ttl = (config.get("cache_ttl_minutes", 15) if config else 15) * 60
                data_stale = data_age > (cache_ttl * 2)
            source_counts = aggregator.last_collect_counts

        # WebSocket server stats
        ws_server = self._ctx.ws_server
        websocket_stats = ws_server.stats if ws_server else None

        # Event bus stats
        event_bus_stats = None
        if aggregator:
            event_bus_stats = aggregator.event_bus.stats

        # Per-source health (last error, success counts, etc.)
        source_health = {}
        if aggregator:
            source_health = aggregator.get_source_health()

        # Node history DB health
        nh = self._ctx.node_history
        node_history_status = {
            "available": bool(nh and nh._conn),
            "observation_count": nh.observation_count if nh else 0,
            "node_count": nh.node_count if nh else 0,
            # Basename only — the full path leaks the OS username (/home/<user>
            # or /root) on the unauthenticated public /api/status (QA maps audit).
            "db_path": Path(str(nh._db_path)).name if nh else None,
        }

        # ru_maxrss is KB on Linux, bytes on macOS. Convert to MB for Linux (our deploy target).
        rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
        preset_key = config.get("region_preset") if config else None
        preset = REGION_PRESETS.get(preset_key, {}) if preset_key else {}
        hardware = {
            "device_model": _cached_device_model(),
            "total_memory_mb": _cached_total_memory_mb(),
            "rss_mb": rss_mb,
            "cpu_count": os.cpu_count() or 0,
            "load_avg": _current_load_avg(),
            "deployment_profile": "lite" if (config and config.is_lite) else "full",
            "region_preset": preset_key,
            "region_label": preset.get("label") or "World",
        }

        self._send_json({
            "status": "ok",
            "extension": "meshforge-maps",
            "version": __version__,
            "sources": config.get_enabled_sources() if config else [],
            "source_counts": source_counts,
            "source_health": source_health,
            "mqtt_live": mqtt_status,
            "mqtt_node_count": mqtt_nodes,
            "mqtt_brokers": aggregator.mqtt_broker_status() if aggregator else [],
            "uptime_seconds": uptime,
            "data_age_seconds": data_age,
            "data_stale": data_stale,
            "node_history": node_history_status,
            "websocket": websocket_stats,
            "event_bus": event_bus_stats,
            "alerts": self._ctx.alert_engine.get_summary() if self._ctx.alert_engine else None,
            "hardware": hardware,
        })

    # Cache for PyPI latest version (avoid hammering PyPI on every request).
    # Guarded by _pypi_cache_lock because multiple request threads can race
    # into a cold-cache refresh simultaneously, otherwise each would issue
    # its own PyPI request and overwrite the shared class attributes.
    _pypi_cache: Dict[str, Any] = {}
    _pypi_cache_time: float = 0.0
    _pypi_cache_lock: threading.Lock = threading.Lock()
    _PYPI_CACHE_TTL = 300  # 5 minutes
    _PYPI_MAX_BYTES = 2_000_000  # Cap PyPI response to 2 MB

    def _serve_dependencies(self) -> None:
        """Serve dependency version information for the System/Upgrade TUI tab."""
        import importlib.metadata as _meta

        packages = [
            ("meshtastic", "Protobuf MQTT decoding & local daemon"),
            ("protobuf", "Protocol buffer serialization"),
            ("paho-mqtt", "Live MQTT subscription"),
            ("websockets", "Real-time WebSocket push"),
            ("pyOpenSSL", "TLS for MQTT connections"),
            ("cryptography", "Cryptographic backend for TLS"),
        ]

        results = []
        for pkg_name, description in packages:
            try:
                installed = _meta.version(pkg_name)
            except _meta.PackageNotFoundError:
                installed = None
            results.append({
                "name": pkg_name,
                "installed_version": installed,
                "description": description,
            })

        # Fetch latest meshtastic version from PyPI (cached). Take the lock
        # for the whole refresh so concurrent requests don't all race into
        # their own PyPI fetch — one fetches, the rest pick up the cache.
        latest_meshtastic = None
        now = time.time()
        with MapRequestHandler._pypi_cache_lock:
            if (now - MapRequestHandler._pypi_cache_time) > self._PYPI_CACHE_TTL:
                try:
                    import urllib.request
                    req = urllib.request.Request(
                        "https://pypi.org/pypi/meshtastic/json",
                        headers={"Accept": "application/json"},
                    )
                    # Cap response size — a compromised mirror or MITM serving
                    # a huge body would otherwise exhaust RAM on the HTTP worker.
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        raw = resp.read(self._PYPI_MAX_BYTES + 1)
                    if len(raw) > self._PYPI_MAX_BYTES:
                        raise ValueError(
                            f"PyPI response exceeded {self._PYPI_MAX_BYTES} bytes"
                        )
                    pypi_data = json.loads(raw.decode("utf-8"))
                    latest_meshtastic = pypi_data.get("info", {}).get("version")
                    if latest_meshtastic is not None:
                        latest_meshtastic = str(latest_meshtastic)[:32]
                    MapRequestHandler._pypi_cache = {"meshtastic": latest_meshtastic}
                    MapRequestHandler._pypi_cache_time = now
                except Exception as e:
                    logger.debug("PyPI version check failed: %s", e)
                    latest_meshtastic = MapRequestHandler._pypi_cache.get("meshtastic")
            else:
                latest_meshtastic = MapRequestHandler._pypi_cache.get("meshtastic")

        # Annotate meshtastic entry with latest version
        for entry in results:
            if entry["name"] == "meshtastic":
                entry["latest_version"] = latest_meshtastic
                if entry["installed_version"] and latest_meshtastic:
                    entry["upgrade_available"] = entry["installed_version"] != latest_meshtastic
                else:
                    entry["upgrade_available"] = None

        # Build upgrade command
        upgrade_parts = ["pip install --upgrade"]
        for entry in results:
            if entry.get("upgrade_available") is True:
                upgrade_parts.append(entry["name"])
        upgrade_cmd = " ".join(upgrade_parts) if len(upgrade_parts) > 2 else None
        if upgrade_cmd is None and latest_meshtastic:
            upgrade_cmd = "pip install --upgrade meshtastic protobuf"

        self._send_json({
            "packages": results,
            "upgrade_command": upgrade_cmd,
            "recommended_version": ">=2.5.0",
        })

    # Minimum response size worth compressing (bytes)
    _GZIP_MIN_SIZE = 1024

    def _send_json(self, data: Any, status: int = 200) -> None:
        self._response_status = status
        try:
            body = json.dumps(data, default=str).encode("utf-8")
        except (TypeError, ValueError) as e:
            logger.error("JSON serialization error: %s", e)
            body = b'{"error": "serialization error"}'
            status = 500
            self._response_status = status

        # Compress if client supports gzip and body is worth compressing
        use_gzip = (
            len(body) >= self._GZIP_MIN_SIZE
            and "gzip" in self.headers.get("Accept-Encoding", "")
        )
        if use_gzip:
            body = gzip.compress(body)

        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        cors_origin = self._get_cors_origin()
        if cors_origin:
            self.send_header("Access-Control-Allow-Origin", cors_origin)
        self.end_headers()
        self.wfile.write(body)

    server_version = "MeshForge-Maps/1.0"

    def version_string(self) -> str:
        return self.server_version

    def _find_map_file(self) -> Optional[Path]:
        """Locate the map HTML file."""
        web_dir = self._ctx.web_dir
        if web_dir:
            p = Path(web_dir) / "meshforge_maps.html"
            if p.exists():
                return p
        # Fallback: relative to this source file
        return Path(__file__).parent.parent / "web" / "meshforge_maps.html"

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("HTTP %s", format % args)


class MapServer:
    """Manages the MeshForge Maps HTTP server lifecycle."""

    def __init__(self, config: MapsConfig):
        self._config = config
        self._aggregator = DataAggregator(config)
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = 0  # Actual bound port
        self._web_dir = str(Path(__file__).parent.parent / "web")

        # WebSocket broadcast server for real-time updates
        self._ws_server: Optional[MapWebSocketServer] = None
        self._ws_port: int = 0

        # Node history DB for trajectory tracking
        self._node_history: Optional[NodeHistoryDB] = None
        try:
            _retention_days = int(config.get_effective("node_history_retention_days", 1))
            _move_threshold = float(config.get_effective(
                "trajectory_move_threshold_meters", 50.0,
            ))
            _per_node_cap = int(config.get_effective(
                "trajectory_rows_per_node", 500,
            ))
            self._node_history = NodeHistoryDB(
                retention_seconds=_retention_days * 24 * 3600,
                move_threshold_meters=_move_threshold,
                trajectory_rows_per_node=_per_node_cap,
            )
            self._aggregator.set_node_history(self._node_history)
        except Exception as e:
            logger.warning("Node history DB not available: %s", e)

        # Shared health state reader for cross-process visibility
        self._shared_health: Optional[SharedHealthStateReader] = None
        try:
            self._shared_health = SharedHealthStateReader()
        except Exception as e:
            logger.debug("Shared health state not available: %s", e)

        # Config drift detection (optional — disable to save ~20 MB)
        _get = getattr(self._config, "get_effective", None) or self._config.get
        self._config_drift: Optional[ConfigDriftDetector] = None
        if _get("enable_config_drift", True):
            self._config_drift = ConfigDriftDetector()
        else:
            logger.info("Config drift detection disabled")

        # Node connectivity state machine (optional — disable to save ~2.6 MB)
        self._node_state: Optional[NodeStateTracker] = None
        if _get("enable_node_state", True):
            self._node_state = NodeStateTracker()
        else:
            logger.info("Node state tracking disabled")

        # Per-node health scoring
        self._health_scorer = NodeHealthScorer()

        # Alert engine for threshold-based monitoring
        self._alert_engine = AlertEngine()

        # node_offline alert scope: only fire for owned/fleet node IDs. This
        # map tracks tens of thousands of FOREIGN external-feed nodes; without
        # scoping, every one that goes quiet fires a CRITICAL node_offline
        # (835k+ fired, all foreign). Empty set = unscoped (alert all, legacy).
        self._owned_node_ids = set(_get("owned_node_ids", []) or [])
        if self._owned_node_ids:
            logger.info("node_offline alerts scoped to %d owned node(s)",
                        len(self._owned_node_ids))
        else:
            logger.info("node_offline alerts UNSCOPED (owned_node_ids empty) — "
                        "all tracked nodes can alert")

        # Periodic offline node check timer
        self._offline_check_timer: Optional[threading.Timer] = None
        self._offline_check_stop = threading.Event()

        # Background data collection timer (keeps cache warm)
        self._bg_collect_timer: Optional[threading.Timer] = None
        self._bg_collect_stop = threading.Event()

        # Historical analytics (optional — disable to save memory)
        self._analytics: Optional[HistoricalAnalytics] = None
        if _get("enable_analytics", True):
            self._analytics = HistoricalAnalytics(
                node_history=self._node_history,
                alert_engine=self._alert_engine,
            )
        else:
            logger.info("Historical analytics disabled")

        # Wire node eviction cleanup to drift detector and state tracker
        if self._aggregator.mqtt_subscriber:
            self._aggregator.mqtt_subscriber.store._on_node_removed = (
                self._handle_node_removed
            )

        # Meshtastic API proxy (serves meshtasticd-compatible JSON endpoints)
        self._proxy: Optional[MeshtasticApiProxy] = None
        if config.get("enable_meshtastic", True):
            mqtt_store = None
            if self._aggregator.mqtt_subscriber:
                mqtt_store = self._aggregator.mqtt_subscriber.store
            self._proxy = MeshtasticApiProxy(
                mqtt_store=mqtt_store,
                port=config.get("meshtastic_proxy_port", 4404),
            )

    def start(self) -> bool:
        """Start the HTTP server in a background thread.

        Returns True if the server started successfully, False otherwise.
        Tries the configured port first, then falls back up to 4 adjacent ports.
        """
        base_port = self._config.get("http_port", 8808)
        http_host = self._config.get("http_host", "127.0.0.1")
        last_error: Optional[Exception] = None

        rpm = int(self._config.get("rate_limit_per_minute") or 0)
        rate_limiter = RateLimiter(requests_per_minute=rpm) if rpm > 0 else None
        for offset in range(5):
            port = base_port + offset
            try:
                ctx = MapServerContext(
                    aggregator=self._aggregator,
                    config=self._config,
                    web_dir=self._web_dir,
                    start_time=time.time(),
                    node_history=self._node_history,
                    shared_health=self._shared_health,
                    config_drift=self._config_drift,
                    node_state=self._node_state,
                    health_scorer=self._health_scorer,
                    alert_engine=self._alert_engine,
                    analytics=self._analytics,
                    proxy=self._proxy,
                    api_key=self._config.get("api_key"),
                    rate_limiter=rate_limiter,
                    enable_hsts=bool(self._config.get("enable_hsts", False)),
                    trusted_proxies=frozenset(
                        self._config.get("trusted_proxies") or []),
                )
                self._server = MeshForgeHTTPServer(
                    (http_host, port), MapRequestHandler, context=ctx,
                )

                self._thread = threading.Thread(
                    target=self._server.serve_forever,
                    name="meshforge-maps-http",
                    daemon=True,
                )
                self._thread.start()
                self._port = port
                if offset > 0:
                    logger.warning(
                        "Port %d in use, MeshForge Maps started on http://%s:%d",
                        base_port, http_host, port,
                    )
                else:
                    logger.info("MeshForge Maps server started on http://%s:%d", http_host, port)

                # Subscribe node history recording to position events
                if self._node_history:
                    self._aggregator.event_bus.subscribe(
                        EventType.NODE_POSITION, self._record_node_position,
                    )

                # Subscribe config drift and node state to info/telemetry events
                self._aggregator.event_bus.subscribe(
                    EventType.NODE_INFO, self._handle_node_info_for_drift,
                )
                self._aggregator.event_bus.subscribe(
                    EventType.NODE_POSITION, self._handle_heartbeat,
                )
                self._aggregator.event_bus.subscribe(
                    EventType.NODE_TELEMETRY, self._handle_heartbeat,
                )
                self._aggregator.event_bus.subscribe(
                    EventType.NODE_INFO, self._handle_heartbeat,
                )

                # Subscribe alert engine to telemetry events for evaluation
                self._aggregator.event_bus.subscribe(
                    EventType.NODE_TELEMETRY, self._handle_telemetry_for_alerts,
                )

                # Start periodic offline node detection
                self._schedule_offline_check()

                # Start background data collection (5s delay for MQTT to connect)
                self._schedule_bg_collect()

                # Start Meshtastic API proxy (non-fatal if it fails)
                if self._proxy:
                    if not self._proxy.start():
                        logger.warning(
                            "Meshtastic API proxy failed to start; "
                            "map server continues without proxy"
                        )

                # Start WebSocket server on adjacent port
                self._start_websocket(port + 1)
                return True
            except OSError as e:
                last_error = e
                logger.debug("Port %d unavailable: %s", port, e)
                continue

        logger.error(
            "Failed to start map server on ports %d-%d: %s",
            base_port, base_port + 4, last_error,
        )
        return False

    def _handle_node_info_for_drift(self, event: Event) -> None:
        """Feed node info events to config drift detector."""
        if not self._config_drift or not isinstance(event, NodeEvent):
            return
        data = event.data or {}
        self._config_drift.check_node(
            event.node_id,
            **{k: v for k, v in data.items() if v is not None},
        )

    def _handle_node_removed(self, node_id: str) -> None:
        """Clean up drift, state, and health tracking when a node is evicted."""
        if self._config_drift:
            self._config_drift.remove_node(node_id)
        if self._node_state:
            self._node_state.remove_node(node_id)
        self._health_scorer.remove_node(node_id)

    def _handle_heartbeat(self, event: Event) -> None:
        """Feed any node event as a heartbeat to the state tracker."""
        if not self._node_state or not isinstance(event, NodeEvent):
            return
        # Every NodeEvent comes from the Meshtastic MQTT subscriber
        self._node_state.record_heartbeat(event.node_id, network="meshtastic")

    def _handle_telemetry_for_alerts(self, event: Event) -> None:
        """Evaluate alert rules against incoming telemetry data.

        Triggered alerts are published as ALERT_FIRED events on the EventBus,
        which propagates them to WebSocket clients via the wildcard subscriber.
        """
        if not isinstance(event, NodeEvent):
            return
        props = event.data or {}
        # Get health score if available
        health_entry = self._health_scorer.get_node_score(event.node_id)
        health_score = health_entry["score"] if health_entry else None
        triggered = self._alert_engine.evaluate_node(
            event.node_id, props, health_score=health_score,
        )
        # Publish each triggered alert as an ALERT_FIRED event
        for alert in triggered:
            self._publish_alert_event(alert)

    def _schedule_offline_check(self) -> None:
        """Schedule the next periodic offline node check."""
        if self._offline_check_stop.is_set():
            return
        self._offline_check_timer = threading.Timer(60.0, self._check_offline_nodes)
        self._offline_check_timer.daemon = True
        self._offline_check_timer.start()

    @staticmethod
    def _offline_in_scope(node_id: str, owned_ids: set) -> bool:
        """Whether node_id should fire a node_offline alert.

        Empty owned_ids = unscoped (alert all, legacy). Otherwise only owned
        nodes alert — foreign external-feed nodes are tracked for the map but
        never fire CRITICAL offline alerts.
        """
        return (not owned_ids) or (node_id in owned_ids)

    def _check_offline_nodes(self) -> None:
        """Check all tracked nodes for offline transitions and fire alerts."""
        try:
            if not self._node_state:
                return
            newly_offline = self._node_state.check_offline()
            for node_id in newly_offline:
                # Scope: skip foreign nodes (only owned/fleet IDs alert).
                if not self._offline_in_scope(node_id, self._owned_node_ids):
                    continue
                info = self._node_state.get_node_info(node_id)
                if not info:
                    continue
                last_seen = info.get("last_seen", 0)
                alert = self._alert_engine.evaluate_offline(
                    node_id, last_seen=last_seen,
                    offline_threshold=self._node_state.offline_threshold_for(node_id),
                )
                if alert:
                    self._publish_alert_event(alert)
        except Exception as e:
            logger.warning("Offline check failed: %s", e)
        finally:
            # Reschedule for the next cycle
            self._schedule_offline_check()

    def _schedule_bg_collect(self, delay: float = 5.0) -> None:
        """Schedule the next background data collection cycle."""
        if self._bg_collect_stop.is_set():
            return
        logger.debug("Background collection scheduled in %.0fs", delay)
        self._bg_collect_timer = threading.Timer(delay, self._bg_collect)
        self._bg_collect_timer.daemon = True
        self._bg_collect_timer.start()

    def _bg_collect(self) -> None:
        """Run collect_all() in the background, then reschedule."""
        logger.info("Background collection starting")
        try:
            result = self._aggregator.collect_all()
            features = result.get("features", []) if result else []
            count = len(features)
            logger.info("Background collection complete: %d nodes", count)
            # Feed batch-collected nodes into NodeStateTracker so that
            # nodes from meshmap.net, AREDN worldmap, MeshCore etc. get
            # heartbeats and reliability scores instead of being invisible
            # to the state tracker.
            hb_count = 0
            if self._node_state:
                for f in features:
                    fp = f.get("properties", {})
                    node_id = fp.get("id")
                    network = fp.get("network", "")
                    ls = fp.get("last_seen")
                    if network == "meshtastic":
                        ls = heard_epoch(ls)
                    if node_id and ls:
                        try:
                            self._node_state.record_heartbeat(
                                node_id, timestamp=float(ls), network=network,
                            )
                            hb_count += 1
                        except (ValueError, TypeError):
                            pass
            if hb_count:
                logger.debug("Recorded %d batch heartbeats", hb_count)
            # Wait for observation recording thread, then prune + log DB status
            obs = self._aggregator._obs_thread
            if obs:
                obs.join(timeout=30)
            nh = self._node_history
            if nh:
                nh.prune_old_data()
                logger.info("Node history: %d observations, %d nodes",
                            nh.observation_count, nh.node_count)
            else:
                logger.warning("Node history DB not available — analytics disabled")
        except Exception as e:
            logger.warning("Background collection failed: %s", e)
        finally:
            self._schedule_bg_collect(delay=120.0)

    def _publish_alert_event(self, alert: "Alert") -> None:
        """Publish an alert as an ALERT_FIRED event on the EventBus."""
        try:
            alert_event = Event(
                event_type=EventType.ALERT_FIRED,
                source="alert_engine",
                data=alert.to_dict(),
            )
            self._aggregator.event_bus.publish(alert_event)
        except Exception as e:
            logger.warning("Failed to publish alert event: %s", e)

    def _start_websocket(self, ws_port: int) -> None:
        """Start the WebSocket server and wire it to the event bus.

        Tries the given port first, then falls back up to 4 adjacent ports
        (matching the HTTP server fallback pattern).
        """
        ws_host = self._config.get("ws_host", "127.0.0.1")
        ws_allowed_origins = self._config.get("ws_allowed_origins", []) or []
        for offset in range(5):
            port = ws_port + offset
            self._ws_server = MapWebSocketServer(
                host=ws_host,
                port=port,
                history_size=50,
                allowed_origins=ws_allowed_origins,
            )
            if self._ws_server.start():
                self._ws_port = port
                if offset > 0:
                    logger.warning(
                        "WebSocket port %d in use, started on ws://%s:%d",
                        ws_port, ws_host, port,
                    )
                # Subscribe to all node events and forward to WebSocket clients
                self._aggregator.event_bus.subscribe(
                    None, self._forward_to_websocket,
                )
                # Attach WS server ref so status handler can report stats
                if self._server:
                    self._server.context.ws_server = self._ws_server
                return
        # All ports failed
        logger.info("WebSocket server not started (optional dependency or ports unavailable)")
        self._ws_server = None

    def _record_node_position(self, event: Event) -> None:
        """Record node position to history DB when position events arrive."""
        if not self._node_history:
            return
        if not isinstance(event, NodeEvent):
            return
        if event.lat is None or event.lon is None:
            return
        self._node_history.record_observation(
            node_id=event.node_id,
            lat=event.lat,
            lon=event.lon,
            network=event.source or "mqtt",
        )

    def _forward_to_websocket(self, event: Event) -> None:
        """Bridge an event bus event to WebSocket broadcast."""
        if not self._ws_server:
            return
        msg: Dict[str, Any] = {
            "type": event.event_type.value,
            "timestamp": event.timestamp,
            "source": event.source,
        }
        if isinstance(event, NodeEvent):
            msg["node_id"] = event.node_id
            if event.lat is not None:
                msg["lat"] = event.lat
            if event.lon is not None:
                msg["lon"] = event.lon
        if event.data:
            msg["data"] = event.data
        self._ws_server.broadcast(msg)

    def stop(self) -> None:
        """Stop the HTTP server, WebSocket server, and clean up all resources."""
        # Cancel offline check timer
        self._offline_check_stop.set()
        if self._offline_check_timer:
            self._offline_check_timer.cancel()
            self._offline_check_timer = None
        # Cancel background collection timer
        self._bg_collect_stop.set()
        if self._bg_collect_timer:
            self._bg_collect_timer.cancel()
            self._bg_collect_timer = None
        if self._proxy:
            self._proxy.stop()
            self._proxy = None
        if self._ws_server:
            self._ws_server.shutdown()
            self._ws_server = None
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            logger.info("MeshForge Maps server stopped")
        # Wait for the HTTP server thread to fully exit before releasing
        # the port, preventing "Address already in use" on rapid restart
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                logger.warning("HTTP server thread did not exit within 5s")
        self._aggregator.shutdown()
        if self._node_history:
            self._node_history.close()
            self._node_history = None
        if self._shared_health:
            self._shared_health.close()
            self._shared_health = None
        self._server = None
        self._thread = None

    @property
    def port(self) -> int:
        """The actual port the server bound to (0 if not started)."""
        return self._port

    @property
    def ws_port(self) -> int:
        """The WebSocket server port (0 if not started)."""
        return self._ws_port

    @property
    def aggregator(self) -> DataAggregator:
        return self._aggregator

    @property
    def alert_engine(self) -> AlertEngine:
        return self._alert_engine

    @property
    def node_history(self) -> Optional[NodeHistoryDB]:
        return self._node_history
