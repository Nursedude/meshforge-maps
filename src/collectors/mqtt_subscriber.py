"""
MeshForge Maps - MQTT Live Subscriber for Meshtastic

Real-time MQTT subscription to meshtastic nodes via the public broker.
Inspired by liamcottle/meshtastic-map architecture.

Connects to mqtt.meshtastic.org and subscribes to msh/# topic tree.
Processes ServiceEnvelope protobuf packets for:
  - POSITION_APP     (portnum 3)  -> node coordinates
  - NODEINFO_APP     (portnum 4)  -> node identity
  - NEIGHBORINFO_APP (portnum 71) -> mesh topology links
  - TELEMETRY_APP    (portnum 67) -> battery, voltage, env sensors

Dependencies (optional -- graceful fallback if missing):
  - paho-mqtt: MQTT client library
  - meshtastic: protobuf definitions for ServiceEnvelope decoding

Without dependencies, falls back to reading MeshForge's MQTT cache file.

Reference: https://meshtastic.org/docs/software/integrations/mqtt/
"""

import json
import logging
import math
import socket
import ssl
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .base import ONLINE_THRESHOLDS

logger = logging.getLogger(__name__)

# MQTT broker defaults
DEFAULT_BROKER = "mqtt.meshtastic.org"
DEFAULT_PORT = 1883
DEFAULT_TOPIC = "msh/#"
# Portnum constants (from meshtastic protobuf)
PORTNUM_POSITION = 3
PORTNUM_NODEINFO = 4
PORTNUM_TELEMETRY = 67
PORTNUM_NEIGHBORINFO = 71
PORTNUM_TRACEROUTE = 70
PORTNUM_MAP_REPORT = 73

# How long before get_all_nodes() marks a node offline (seconds). It only
# marks: a node leaves the store at NODE_REMOVE_THRESHOLD.
NODE_STALE_THRESHOLD = ONLINE_THRESHOLDS["mqtt"]

# How long before a node is removed from the store entirely (seconds)
NODE_REMOVE_THRESHOLD = 259200  # 72 hours

# Maximum nodes to keep in memory to prevent unbounded growth
MAX_NODES = 10000

# Maximum MQTT payload size to process (bytes) -- reject oversized payloads
MAX_PAYLOAD_SIZE = 65536  # 64 KB

# Per-field caps for untrusted broker-supplied node strings. The MapReport path
# capped inline; the NODEINFO + JSON paths did not, so an oversize long_name
# from the public broker could multiply across up to MAX_NODES stored entries
# (~OOM on a Pi). Applied at the update_nodeinfo store chokepoint so every path
# is covered (QA maps audit 2026-07-05).
_NODE_NAME_CAP = 40
_NODE_SHORT_CAP = 8
_NODE_HW_CAP = 32
_NODE_ROLE_CAP = 16

# Max length of a node-dict KEY. The protobuf paths always derive a formatted
# `!%08x` id (bounded), but the JSON fallback takes `sender` verbatim when it
# is a string — so a crafted 64 KB `sender` from the public broker became a
# node-dict key, cached and served out /api/nodes. The label caps above bound
# VALUES; MAX_NODES bounds the node COUNT; neither bounds per-KEY size. Gate
# at the store chokepoint so every ingestion path is covered (2026-07-09
# frontier review of the maps protobuf-subscriber twin; mirrors the MeshForge
# _ensure_node node-key gate).
_MAX_NODE_KEY_LEN = 32

# Ids that name no node: an unset ``from`` and the broadcast address.
_NOBODY_IDS = ("!00000000", "!ffffffff")

# Default Meshtastic LongFast channel AES key (well-known public PSK)
# This is the expanded form of the 1-byte default PSK (AQ== / 0x01).
# All Meshtastic devices ship with this key on the default channel.
_DEFAULT_KEY = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")

# Try to import cryptography for AES-CTR decryption
try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    _HAS_CRYPTO = True
except ImportError:
    _HAS_CRYPTO = False


# Import protobuf DecodeError for silent error handling (optional)
try:
    from google.protobuf.message import DecodeError as _ProtobufDecodeError
except ImportError:
    _ProtobufDecodeError = None

# Exception types that are silently counted (not logged individually)
_SILENT_ERRORS = [ValueError, TypeError, KeyError, AttributeError]
if _ProtobufDecodeError is not None:
    _SILENT_ERRORS.append(_ProtobufDecodeError)
_SILENT_ERRORS = tuple(_SILENT_ERRORS)


def _wire_id(value: Any) -> Any:
    """A node number as ``!xxxxxxxx``; "" for a number no node can have.

    Anything else is returned as is, for the store's key check to judge.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return f"!{value:08x}" if 0 <= value <= 0xFFFFFFFF else ""
    return value


def _try_import_paho():
    """Try to import paho-mqtt. Returns (Client class, CallbackAPIVersion) or (None, None)."""
    try:
        import paho.mqtt.client as mqtt
        api_version = getattr(mqtt, "CallbackAPIVersion", None)
        return mqtt, api_version
    except ImportError:
        return None, None


def _try_import_meshtastic():
    """Try to import meshtastic protobuf defs. Returns module or None."""
    try:
        from meshtastic.protobuf import mqtt_pb2, mesh_pb2, portnums_pb2, telemetry_pb2
        return {
            "mqtt_pb2": mqtt_pb2,
            "mesh_pb2": mesh_pb2,
            "portnums_pb2": portnums_pb2,
            "telemetry_pb2": telemetry_pb2,
        }
    except ImportError:
        return None


def _sent(msg: Any, field: str) -> Any:
    """A protobuf field's value, or None when the node did not send it.

    An unset optional field reads as 0. A field with no presence bit (older
    schema, all of local_stats) cannot say, so its value is used as it is.
    """
    try:
        if not msg.HasField(field):
            return None
    except ValueError:    # no presence bit, or not in this schema
        pass
    return getattr(msg, field, None)


def _safe_float(value: Any, low: float, high: float) -> Optional[float]:
    """Validate and clamp a numeric value to a range. Returns None if invalid."""
    if value is None:
        return None
    try:
        v = float(value)
        if math.isnan(v) or math.isinf(v):
            return None
        if not (low <= v <= high):
            return None
        return v
    except (ValueError, TypeError):
        return None


def _safe_int(value: Any, low: int, high: int) -> Optional[int]:
    """Validate and clamp an integer value to a range. Returns None if invalid."""
    if value is None:
        return None
    try:
        v = int(value)
        if not (low <= v <= high):
            return None
        return v
    except (ValueError, TypeError):
        return None


# 5-tier SNR quality classification (aligned with meshforge core topology_visualizer)
SNR_TIERS = [
    (8.0,   "excellent", "#4caf50"),   # Green
    (5.0,   "good",      "#8bc34a"),   # Light green
    (0.0,   "marginal",  "#ffeb3b"),   # Yellow
    (-10.0, "poor",      "#ff9800"),   # Orange
]
SNR_DEFAULT = ("bad", "#f44336")       # Red (SNR < -10)
SNR_UNKNOWN = ("unknown", "#9e9e9e")   # Grey (no SNR data)


def _classify_snr(snr: Optional[float]) -> tuple:
    """Classify SNR value into quality tier and color.

    Returns (quality_label, hex_color) tuple.
    """
    if snr is None:
        return SNR_UNKNOWN
    try:
        snr_val = float(snr)
    except (ValueError, TypeError):
        return SNR_UNKNOWN
    for threshold, label, color in SNR_TIERS:
        if snr_val > threshold:
            return (label, color)
    return SNR_DEFAULT


class MQTTNodeStore:
    """Thread-safe in-memory store for live MQTT node data.

    Stores nodes as dicts keyed by node ID (hex string like '!a1b2c3d4').
    Each entry contains position, identity, telemetry, and topology links.
    """

    def __init__(self, stale_seconds: int = NODE_STALE_THRESHOLD,
                 remove_seconds: int = NODE_REMOVE_THRESHOLD,
                 max_nodes: int = MAX_NODES,
                 on_node_removed: Optional[Callable[[str], None]] = None):
        self._nodes: Dict[str, Dict[str, Any]] = {}
        self._neighbors: Dict[str, List[Dict[str, Any]]] = {}  # node_id -> [{neighbor_id, snr}]
        self._lock = threading.Lock()
        self._stale_seconds = stale_seconds
        self._remove_seconds = remove_seconds
        self._max_nodes = max_nodes
        self._on_node_removed = on_node_removed
        # Witness for keys refused by _key_ok (implausible/oversize node ids
        # from the untrusted JSON path). Written only on the single MQTT
        # network thread; read for get_stats.
        self._rejected_keys = 0

    @property
    def rejected_keys(self) -> int:
        return self._rejected_keys

    def _key_ok(self, node_id: Any) -> bool:
        """True iff node_id is a plausible node-dict key. Refuses non-strings
        (an attacker `sender` can be a dict/list), oversize strings (the
        OOM vector) and ids that name no node. Bumps the rejection witness on
        failure so a probe can see refusals instead of a silent drop."""
        if (isinstance(node_id, str) and 0 < len(node_id) <= _MAX_NODE_KEY_LEN
                and node_id.lower() not in _NOBODY_IDS):
            return True
        self._rejected_keys += 1
        return False

    def mark_heard(self, node_id: str) -> None:
        """A packet FROM this node was just received. No effect on a node the
        store does not hold: the update_* call that adds it marks it."""
        with self._lock:
            node = self._nodes.get(node_id)
            if node is not None:
                node["last_seen"] = int(time.time())

    def update_position(self, node_id: str, lat: float, lon: float,
                        altitude: Optional[int] = None, timestamp: Optional[int] = None,
                        heard: bool = True) -> None:
        """``heard=False``: the message does not say it came from this node."""
        if not self._key_ok(node_id):
            return
        evicted_id = None
        with self._lock:
            if node_id not in self._nodes and len(self._nodes) >= self._max_nodes:
                evicted_id = self._evict_oldest_locked()
            node = self._nodes.setdefault(node_id, {"id": node_id})
            node["latitude"] = lat
            node["longitude"] = lon
            if altitude is not None:
                node["altitude"] = altitude
            if heard:
                node["last_seen"] = timestamp or int(time.time())
                node["is_online"] = True
        # Invoke removal callback outside lock to prevent deadlock
        cb = self._on_node_removed
        if evicted_id and cb:
            try:
                cb(evicted_id)
            except Exception as e:
                logger.debug("on_node_removed callback error: %s", e)

    def update_nodeinfo(self, node_id: str, long_name: str = "",
                        short_name: str = "", hw_model: str = "",
                        role: str = "", heard: bool = True) -> None:
        # Cap untrusted broker strings at the store chokepoint so the NODEINFO
        # and JSON ingestion paths get the protection the MapReport path applies
        # inline — an oversize field would otherwise multiply across up to
        # MAX_NODES stored entries and out to every /api/nodes/geojson response.
        if not self._key_ok(node_id):
            return
        long_name = (str(long_name) if long_name else "")[:_NODE_NAME_CAP]
        short_name = (str(short_name) if short_name else "")[:_NODE_SHORT_CAP]
        hw_model = (str(hw_model) if hw_model else "")[:_NODE_HW_CAP]
        role = (str(role) if role else "")[:_NODE_ROLE_CAP]
        with self._lock:
            node = self._nodes.setdefault(node_id, {"id": node_id})
            if long_name:
                node["name"] = long_name
            if short_name:
                node["short_name"] = short_name
            if hw_model:
                node["hardware"] = hw_model
            if role:
                node["role"] = role
            if heard:
                node["last_seen"] = int(time.time())

    def update_telemetry(self, node_id: str, battery: Optional[int] = None,
                         voltage: Optional[float] = None,
                         temperature: Optional[float] = None,
                         humidity: Optional[float] = None,
                         pressure: Optional[float] = None,
                         channel_util: Optional[float] = None,
                         air_util_tx: Optional[float] = None,
                         iaq: Optional[int] = None,
                         **extra: Any) -> None:
        if not self._key_ok(node_id):
            return
        with self._lock:
            node = self._nodes.setdefault(node_id, {"id": node_id})
            if battery is not None:
                node["battery"] = battery
            if voltage is not None:
                node["voltage"] = voltage
            if temperature is not None:
                node["temperature"] = temperature
            if humidity is not None:
                node["humidity"] = humidity
            if pressure is not None:
                node["pressure"] = pressure
            if channel_util is not None:
                node["channel_util"] = channel_util
            if air_util_tx is not None:
                node["air_util_tx"] = air_util_tx
            if iaq is not None:
                node["iaq"] = iaq
            # Store any additional telemetry fields (air quality, health, etc.)
            for key, value in extra.items():
                if value is not None:
                    node[key] = value
            node["last_seen"] = int(time.time())

    def update_neighbors(self, node_id: str,
                         neighbors: List[Dict[str, Any]]) -> None:
        if not self._key_ok(node_id):
            return
        with self._lock:
            self._neighbors[node_id] = neighbors

    def get_node(self, node_id: str) -> Optional[Dict[str, Any]]:
        """Return a single node by ID, or None if not found.

        Accepts IDs with or without '!' prefix. Returns a copy.
        """
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None:
                # Try alternate form: with/without '!' prefix
                alt = node_id.lstrip("!") if node_id.startswith("!") else f"!{node_id}"
                node = self._nodes.get(alt)
            if node is None:
                return None
            return dict(node)

    def get_all_nodes(self) -> List[Dict[str, Any]]:
        """Return all nodes with valid coordinates, stale ones marked offline.

        Returns copies of node dicts; does not mutate the store.
        """
        from .base import validate_coordinates

        now = int(time.time())
        with self._lock:
            result = []
            for node in self._nodes.values():
                coords = validate_coordinates(
                    node.get("latitude"), node.get("longitude")
                )
                if coords is None:
                    continue
                copy = dict(node)
                last_seen = copy.get("last_seen", 0)
                if (now - last_seen) > self._stale_seconds:
                    copy["is_online"] = False
                result.append(copy)
            return result

    def get_topology_links(self) -> List[Dict[str, Any]]:
        """Return neighbor/link data for topology visualization."""
        from .base import validate_coordinates

        with self._lock:
            links = []
            for node_id, neighbors in self._neighbors.items():
                source = self._nodes.get(node_id, {})
                src_coords = validate_coordinates(
                    source.get("latitude"), source.get("longitude")
                )
                if src_coords is None:
                    continue
                for neighbor in neighbors:
                    nid = neighbor.get("node_id", "")
                    target = self._nodes.get(nid, {})
                    tgt_coords = validate_coordinates(
                        target.get("latitude"), target.get("longitude")
                    )
                    if tgt_coords is None:
                        continue
                    links.append({
                        "source": node_id,
                        "target": nid,
                        "source_lat": src_coords[0],
                        "source_lon": src_coords[1],
                        "target_lat": tgt_coords[0],
                        "target_lon": tgt_coords[1],
                        "snr": neighbor.get("snr"),
                    })
            return links

    def get_topology_geojson(self) -> Dict[str, Any]:
        """Return topology as a GeoJSON FeatureCollection with SNR-colored edges.

        Each link is a GeoJSON Feature with LineString geometry and properties
        including SNR value, quality tier, and color for direct rendering.

        5-tier SNR quality scale (aligned with meshforge core):
          - Excellent (SNR > 8):    #4caf50 (green)
          - Good (SNR 5-8):         #8bc34a (light green)
          - Marginal (SNR 0-5):     #ffeb3b (yellow)
          - Poor (SNR -10-0):       #ff9800 (orange)
          - Bad (SNR < -10):        #f44336 (red)
          - Unknown (no SNR):       #9e9e9e (grey)
        """
        from .base import make_link_feature

        links = self.get_topology_links()
        features = []
        for link in links:
            snr = link.get("snr")
            quality, color = _classify_snr(snr)
            feature = make_link_feature(
                link["source"], link["target"],
                (link["source_lon"], link["source_lat"]),
                (link["target_lon"], link["target_lat"]),
                snr=snr, quality=quality, color=color,
            )
            features.append(feature)
        return {
            "type": "FeatureCollection",
            "features": features,
            "properties": {
                "link_count": len(features),
            },
        }

    @property
    def node_count(self) -> int:
        with self._lock:
            return len(self._nodes)

    def cleanup_stale_nodes(self) -> int:
        """Remove nodes not seen for longer than remove_seconds.

        Returns the number of nodes removed.
        """
        now = int(time.time())
        removed_ids: List[str] = []
        with self._lock:
            stale_ids = [
                nid for nid, node in self._nodes.items()
                if (now - node.get("last_seen", 0)) > self._remove_seconds
            ]
            for nid in stale_ids:
                del self._nodes[nid]
                self._neighbors.pop(nid, None)
                removed_ids.append(nid)
        # Notify dependent modules outside the lock
        cb = self._on_node_removed
        if cb and removed_ids:
            for nid in removed_ids:
                try:
                    cb(nid)
                except Exception as e:
                    logger.debug("on_node_removed callback error: %s", e)
        if removed_ids:
            logger.debug("Cleaned up %d stale nodes from MQTT store", len(removed_ids))
        return len(removed_ids)

    def _evict_oldest_locked(self) -> Optional[str]:
        """Evict the oldest node to make room. Must be called with lock held.

        Returns the evicted node ID, or None if no eviction occurred.
        """
        if not self._nodes:
            return None
        oldest_id = min(
            self._nodes,
            key=lambda nid: self._nodes[nid].get("last_seen", 0),
        )
        del self._nodes[oldest_id]
        self._neighbors.pop(oldest_id, None)
        return oldest_id


class MQTTSubscriber:
    """Live MQTT subscriber for Meshtastic network.

    Connects to the public Meshtastic MQTT broker and processes
    ServiceEnvelope protobuf packets in real-time.

    Falls back gracefully if paho-mqtt or meshtastic packages
    are not installed.
    """

    def __init__(
        self,
        broker: str = DEFAULT_BROKER,
        port: int = DEFAULT_PORT,
        topic: str = DEFAULT_TOPIC,
        username: Optional[str] = None,
        password: Optional[str] = None,
        tls: Optional[bool] = None,
        node_store: Optional[MQTTNodeStore] = None,
        on_node_update: Optional[Callable] = None,
        event_bus: Optional[Any] = None,
    ):
        self._broker = broker
        self._port = port
        self._topic = topic
        self._username = username
        self._password = password
        # Default to TLS when credentials are provided (protect passwords)
        self._tls = tls if tls is not None else (username is not None)
        self._store = node_store or MQTTNodeStore()
        self._on_node_update = on_node_update
        self._event_bus = event_bus
        self._client = None
        self._thread: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._stop_event = threading.Event()
        self._connected = threading.Event()
        self._last_error: Optional[str] = None  # a word, for /api/status
        self._stats_lock = threading.Lock()
        self._messages_received: int = 0
        self._decrypt_skipped: int = 0
        # Processing BUGS are a separate bucket from expected decrypt skips:
        # folding them into _decrypt_skipped made 100%-dead processing look
        # like normal encrypted traffic (MF 2026-07-09 subscriber pass,
        # ported 2026-08-06).
        self._processing_errors: int = 0
        self._last_processing_warn: float = 0.0
        self._proto = _try_import_meshtastic()

        mqtt_mod, api_version = _try_import_paho()
        self._mqtt_mod = mqtt_mod
        self._api_version = api_version

    @property
    def available(self) -> bool:
        """Whether paho-mqtt is available for live subscription."""
        return self._mqtt_mod is not None

    @property
    def store(self) -> MQTTNodeStore:
        return self._store

    def start(self) -> bool:
        """Start the MQTT subscriber in a background thread.

        Returns True if started successfully, False if dependencies missing.
        """
        if not self._mqtt_mod:
            logger.info("paho-mqtt not installed; MQTT live subscription disabled")
            return False

        if self._running.is_set():
            return True

        try:
            mqtt = self._mqtt_mod
            if self._api_version and hasattr(self._api_version, "VERSION2"):
                self._client = mqtt.Client(self._api_version.VERSION2)
            else:
                self._client = mqtt.Client()

            # Set credentials for private broker (upstream: private MQTT support)
            if self._username:
                self._client.username_pw_set(self._username, self._password or "")

            # Enable TLS for encrypted broker connections
            if self._tls:
                try:
                    self._client.tls_set(cert_reqs=ssl.CERT_REQUIRED,
                                         tls_version=ssl.PROTOCOL_TLS_CLIENT)
                except Exception as e:
                    # Asked for TLS: no connection beats one in the clear.
                    self._last_error = "tls_setup_failed"
                    logger.error("MQTT TLS setup failed, not connecting to %s: %s",
                                 self._broker, e)
                    return False
                logger.info("MQTT TLS enabled for %s:%d", self._broker, self._port)

            self._client.on_connect = self._on_connect
            self._client.on_message = self._on_message
            self._client.on_disconnect = self._on_disconnect
            self._client.on_connect_fail = self._on_connect_fail

            self._running.set()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="meshforge-maps-mqtt",
                daemon=True,
            )
            self._thread.start()
            logger.info("MQTT subscriber starting: %s:%d topic=%s",
                        self._broker, self._port, self._topic)
            return True
        except Exception as e:
            logger.error("Failed to start MQTT subscriber: %s", e)
            self._running.clear()
            return False

    def stop(self) -> None:
        """Stop the MQTT subscriber gracefully."""
        self._stop_event.set()
        self._running.clear()
        client = self._client
        if client:
            try:
                client.disconnect()
            except Exception as e:
                logger.warning("MQTT disconnect error: %s", e)
            try:
                # Use loop_stop with a timeout thread to avoid hanging
                stop_thread = threading.Thread(
                    target=client.loop_stop, daemon=True
                )
                stop_thread.start()
                stop_thread.join(timeout=5)
                if stop_thread.is_alive():
                    logger.warning("MQTT loop_stop did not complete within 5s")
            except Exception as e:
                logger.debug("MQTT loop_stop error: %s", e)
        # Wait for the main subscriber thread to exit
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                logger.warning("MQTT subscriber thread did not exit within 5s")
        # Safe to null these: the loop_stop daemon thread (if still alive)
        # will die with the process since it's marked daemon=True.
        self._client = None
        self._thread = None
        self._connected.clear()
        self._stop_event.clear()
        logger.info("MQTT subscriber stopped")

    def link_status(self) -> Dict[str, Any]:
        """Is the broker connected, encrypted, and if not connected, why."""
        return {"connected": self._connected.is_set(), "tls": bool(self._tls),
                "last_error": self._last_error}

    def get_stats(self) -> Dict[str, Any]:
        """Return MQTT subscriber statistics (upstream: monitoring integration)."""
        with self._stats_lock:
            messages = self._messages_received
            skipped = self._decrypt_skipped
            proc_errors = self._processing_errors
        return {
            "broker": self._broker,
            "port": self._port,
            "topic": self._topic,
            **self.link_status(),
            "running": self._running.is_set(),
            "has_credentials": self._username is not None,
            "messages_received": messages,
            "decrypt_skipped": skipped,
            "processing_errors": proc_errors,
            "node_count": self._store.node_count,
            "protobuf_available": self._proto is not None,
            "nodes_rejected": self._store.rejected_keys,
        }

    def _run_loop(self) -> None:
        """Connection loop with reconnect strategy and periodic stale node cleanup."""
        from ..utils.reconnect import ReconnectStrategy

        strategy = ReconnectStrategy.for_mqtt()
        last_cleanup = time.time()
        while self._running.is_set():
            try:
                # Reachability probe with a bounded per-socket timeout so we
                # fail fast on unreachable brokers without mutating the
                # process-global socket default (which would affect concurrent
                # HTTP collectors running in other threads).
                with socket.create_connection(
                    (self._broker, self._port), timeout=30,
                ):
                    pass
                self._client.connect(self._broker, self._port, keepalive=60)
                connect_time = time.time()
                self._client.loop_forever()
                # Only reset backoff if connection was stable (>30s)
                # Prevents rapid reconnect loops that trigger broker rate-limiting
                if time.time() - connect_time > 30:
                    strategy.reset()
            except Exception as e:
                if not self._running.is_set():
                    break
                # Whatever left loop_forever, nothing is being received now.
                self._connected.clear()
                if isinstance(e, ssl.SSLCertVerificationError):
                    self._last_error = "bad_certificate"
                elif isinstance(e, ssl.SSLError):
                    self._last_error = "tls_failed"
                elif isinstance(e, OSError):
                    self._last_error = "no_answer"
                else:
                    self._last_error = "client_error"  # e.g. a topic paho rejects
                delay = strategy.next_delay()
                logger.warning(
                    "MQTT connection lost: %s, reconnecting in %.1fs (attempt %d)",
                    e,
                    delay,
                    strategy.attempt,
                )
                self._stop_event.wait(delay)
                if self._stop_event.is_set():
                    break

            # Periodic stale node cleanup (every 30 minutes)
            now = time.time()
            if (now - last_cleanup) > 1800:
                self._store.cleanup_stale_nodes()
                last_cleanup = now

    def _on_connect(self, client: Any, userdata: Any, flags: Any,
                    rc: Any, *args: Any) -> None:
        # paho calls this for a refused login too (v2 ReasonCode, v1 int)
        if getattr(rc, "is_failure", rc != 0):
            self._connected.clear()
            self._last_error = "refused"
            logger.warning("MQTT %s refused the connection: %s", self._broker, rc)
            return
        self._last_error = None
        self._connected.set()
        logger.info("MQTT connected to %s (rc=%s), store has %d nodes",
                    self._broker, rc, self._store.node_count)

        # Auto-expand root topics (e.g. "msh/US/HI") to full subscription path
        topic = self._topic
        if not topic.endswith("/#") and "/2/e/" not in topic and "/2/json/" not in topic:
            topic = topic.rstrip("/") + "/2/e/#"
            logger.info("MQTT topic expanded: %s -> %s", self._topic, topic)

        client.subscribe(topic)

        # Also subscribe to JSON topic for pre-decoded packets
        if "/2/e/" in topic:
            json_topic = topic.replace("/2/e/", "/2/json/")
            client.subscribe(json_topic)
            logger.info("MQTT also subscribed to JSON topic: %s", json_topic)

    def _on_connect_fail(self, client: Any, userdata: Any) -> None:
        """paho's own reconnect inside loop_forever could not connect."""
        self._connected.clear()
        self._last_error = "no_answer"

    def _on_disconnect(self, client: Any, userdata: Any, rc: Any,
                       *args: Any) -> None:
        self._connected.clear()
        if self._running.is_set():
            self._last_error = self._last_error or "connection_lost"
            logger.warning("MQTT disconnected (rc=%s), will reconnect", rc)

    def _on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        """Process incoming MQTT message."""
        # Reject oversized payloads with warning (upstream improvement)
        if len(msg.payload) > MAX_PAYLOAD_SIZE:
            # Sanitize topic for logging: strip node-specific segments for privacy
            topic_parts = msg.topic.split("/")
            safe_topic = "/".join(topic_parts[:5]) + "/..." if len(topic_parts) > 5 else msg.topic
            logger.warning(
                "MQTT: rejected oversized payload (%d bytes) on %s",
                len(msg.payload), safe_topic,
            )
            return

        with self._stats_lock:
            self._messages_received += 1

        try:
            # Route JSON topics directly to JSON decoder
            if "/json/" in msg.topic:
                self._decode_json(msg.payload, msg.topic)
            elif self._proto:
                self._decode_protobuf(msg.payload, msg.topic)
            else:
                # Fallback: try JSON (if device has JSON mode enabled)
                self._decode_json(msg.payload, msg.topic)
        except _SILENT_ERRORS:
            # Most public broker traffic uses non-default channel encryption
            # keys, so decryption/decode failures are expected and normal.
            with self._stats_lock:
                self._decrypt_skipped += 1
                count = self._decrypt_skipped
            if count % 1000 == 0:
                logger.info(
                    "MQTT: %d messages skipped (encrypted with non-default channel keys)",
                    count,
                )
        except Exception as e:
            # A processing BUG, not an expected encrypted-traffic skip — count
            # it in its own stat so dead processing is visible in get_stats,
            # and throttle the warning so a systematic bug on public-broker
            # volume cannot flood the journal.
            now = time.monotonic()
            with self._stats_lock:
                self._processing_errors += 1
                count = self._processing_errors
                do_warn = now - self._last_processing_warn >= 60.0
                if do_warn:
                    self._last_processing_warn = now
            if do_warn:
                logger.warning(
                    "MQTT message processing error on %s: %s "
                    "(%d total; further warnings throttled to 1/min)",
                    msg.topic, e, count,
                )

    def _notify_update(self, node_id: str, update_type: str, **kwargs) -> None:
        """Safely invoke the on_node_update callback and publish to event bus."""
        cb = self._on_node_update
        if cb:
            try:
                cb(node_id, update_type)
            except Exception as e:
                logger.debug("on_node_update callback error: %s", e)

        bus = self._event_bus
        if bus:
            self._emit_event(bus, node_id, update_type, **kwargs)

    def _emit_event(self, bus, node_id: str, update_type: str, **kwargs) -> None:
        """Publish a typed event to the event bus."""
        try:
            from ..utils.event_bus import NodeEvent
            factories = {
                "position": NodeEvent.position,
                "nodeinfo": NodeEvent.info,
                "telemetry": NodeEvent.telemetry,
                "topology": NodeEvent.topology,
            }
            factory = factories.get(update_type)
            if factory:
                bus.publish(factory(node_id, source="mqtt", **kwargs))
        except Exception as e:
            logger.warning("Event bus publish error: %s", e)

    def _decode_protobuf(self, payload: bytes, topic: str) -> None:
        """Decode ServiceEnvelope protobuf message."""
        mqtt_pb2 = self._proto["mqtt_pb2"]

        env = mqtt_pb2.ServiceEnvelope()
        env.ParseFromString(payload)

        if not env.packet:
            return

        packet = env.packet
        from_node = _wire_id(packet.sender if hasattr(packet, "sender")
                             else getattr(packet, "from", 0))
        if not self._store._key_ok(from_node):
            return

        if hasattr(packet, "decoded") and packet.decoded:
            decoded = packet.decoded
        elif hasattr(packet, "encrypted") and packet.encrypted:
            decoded = self._try_decrypt(packet)
            if decoded is None:
                return
        else:
            return
        portnum = decoded.portnum
        if portnum:
            # Any packet we can read, not only the types handled below (firmware
            # NodeDB::updateFrom does the same). 0 = still encrypted.
            self._store.mark_heard(from_node)

        if portnum == PORTNUM_POSITION:
            self._handle_position(from_node, decoded.payload)
        elif portnum == PORTNUM_NODEINFO:
            self._handle_nodeinfo(from_node, decoded.payload)
        elif portnum == PORTNUM_TELEMETRY:
            self._handle_telemetry(from_node, decoded.payload)
        elif portnum == PORTNUM_NEIGHBORINFO:
            self._handle_neighborinfo(from_node, decoded.payload)
        elif portnum == PORTNUM_MAP_REPORT:
            self._handle_map_report(from_node, decoded.payload)

    def _try_decrypt(self, packet: Any) -> Any:
        """Attempt to decrypt an encrypted Meshtastic packet using default key.

        Uses AES-128-CTR with the well-known LongFast channel PSK.
        Returns a parsed mesh_pb2.Data object, or None on failure.
        """
        if not _HAS_CRYPTO:
            return None

        mesh_pb2 = self._proto["mesh_pb2"]
        try:
            # Build 16-byte CTR nonce from packet.id and sender/from
            packet_id = getattr(packet, "id", 0)
            from_node = getattr(packet, "sender", 0) or getattr(packet, "from", 0)
            nonce = struct.pack("<QQ", packet_id, from_node)

            cipher = Cipher(algorithms.AES(_DEFAULT_KEY), modes.CTR(nonce))
            decryptor = cipher.decryptor()
            decrypted = decryptor.update(packet.encrypted) + decryptor.finalize()

            data = mesh_pb2.Data()
            data.ParseFromString(decrypted)

            # Sanity check: portnum should be a known value
            if data.portnum < 1 or data.portnum > 256:
                return None
            return data
        except Exception:
            return None

    def _handle_position(self, node_id: str, payload: bytes) -> None:
        from .base import validate_coordinates

        mesh_pb2 = self._proto["mesh_pb2"]
        pos = mesh_pb2.Position()
        pos.ParseFromString(payload)

        coords = validate_coordinates(
            pos.latitude_i, pos.longitude_i, convert_int=True
        )
        if coords is None:
            return
        lat, lon = coords
        alt = _safe_int(pos.altitude, -500, 100000) if pos.altitude != 0 else 0
        self._store.update_position(node_id, lat, lon, altitude=alt)
        self._notify_update(node_id, "position", lat=lat, lon=lon)

    def _handle_nodeinfo(self, node_id: str, payload: bytes) -> None:
        mesh_pb2 = self._proto["mesh_pb2"]
        info = mesh_pb2.User()
        info.ParseFromString(payload)

        self._store.update_nodeinfo(
            node_id,
            long_name=info.long_name,
            short_name=info.short_name,
            hw_model=str(info.hw_model) if info.hw_model else "",
            role=str(info.role) if info.role else "",
        )
        self._notify_update(
            node_id, "nodeinfo",
            long_name=info.long_name,
            short_name=info.short_name,
        )

    def _handle_telemetry(self, node_id: str, payload: bytes) -> None:
        telemetry_pb2 = self._proto["telemetry_pb2"]
        telem = telemetry_pb2.Telemetry()
        telem.ParseFromString(payload)

        if telem.HasField("device_metrics"):
            dm = telem.device_metrics
            # 101 = powered or full. Refusing it kept the last percent on screen.
            battery = _safe_int(_sent(dm, "battery_level"), 0, 101)
            voltage = _safe_float(_sent(dm, "voltage"), 0.0, 100.0)
            channel_util = _safe_float(
                _sent(dm, "channel_utilization"), 0.0, 100.0
            )
            air_util_tx = _safe_float(
                _sent(dm, "air_util_tx"), 0.0, 100.0
            )
            self._store.update_telemetry(
                node_id,
                battery=battery,
                voltage=voltage,
                channel_util=channel_util,
                air_util_tx=air_util_tx,
            )

        # Environmental sensors (temperature, humidity, pressure, IAQ, wind, rain, soil, light)
        if telem.HasField("environment_metrics"):
            em = telem.environment_metrics
            temperature = _safe_float(
                _sent(em, "temperature"), -100.0, 200.0
            )
            humidity = _safe_float(
                _sent(em, "relative_humidity"), 0.0, 100.0
            )
            pressure = _safe_float(
                _sent(em, "barometric_pressure"), 0.0, 2000.0
            )
            iaq = _safe_int(_sent(em, "iaq"), 0, 500)
            self._store.update_telemetry(
                node_id,
                temperature=temperature,
                humidity=humidity,
                pressure=pressure,
                iaq=iaq,
                wind_direction=_safe_int(_sent(em, "wind_direction"), 0, 360),
                wind_speed=_safe_float(_sent(em, "wind_speed"), 0.0, 200.0),
                wind_gust=_safe_float(_sent(em, "wind_gust"), 0.0, 200.0),
                wind_lull=_safe_float(_sent(em, "wind_lull"), 0.0, 200.0),
                rainfall_1h=_safe_float(_sent(em, "rainfall_1h"), 0.0, 500.0),
                rainfall_24h=_safe_float(_sent(em, "rainfall_24h"), 0.0, 2000.0),
                soil_moisture=_safe_float(_sent(em, "soil_moisture"), 0.0, 100.0),
                soil_temperature=_safe_float(_sent(em, "soil_temperature"), -50.0, 100.0),
                lux=_safe_float(_sent(em, "lux"), 0.0, 200000.0),
                uv_lux=_safe_float(_sent(em, "uv_lux"), 0.0, 100000.0),
                radiation=_safe_float(_sent(em, "radiation"), 0.0, 100000.0),
                distance=_safe_float(_sent(em, "distance"), 0.0, 100000.0),
            )

        # Air quality sensors (PM2.5, PM10, CO2, VOC, NOx)
        if telem.HasField("air_quality_metrics"):
            aq = telem.air_quality_metrics
            self._store.update_telemetry(
                node_id,
                pm10_standard=_safe_int(_sent(aq, "pm10_standard"), 0, 10000),
                pm25_standard=_safe_int(_sent(aq, "pm25_standard"), 0, 10000),
                pm100_standard=_safe_int(_sent(aq, "pm100_standard"), 0, 10000),
                pm10_environmental=_safe_int(_sent(aq, "pm10_environmental"), 0, 10000),
                pm25_environmental=_safe_int(_sent(aq, "pm25_environmental"), 0, 10000),
                pm100_environmental=_safe_int(_sent(aq, "pm100_environmental"), 0, 10000),
                co2=_safe_int(_sent(aq, "co2"), 0, 40000),
                pm_voc_idx=_safe_float(_sent(aq, "pm_voc_idx"), 0.0, 500.0),
                pm_nox_idx=_safe_float(_sent(aq, "pm_nox_idx"), 0.0, 500.0),
            )

        # Health sensors (heart rate, SpO2, body temperature)
        if telem.HasField("health_metrics"):
            hm = telem.health_metrics
            self._store.update_telemetry(
                node_id,
                heart_bpm=_safe_int(_sent(hm, "heart_bpm"), 0, 300),
                spo2=_safe_int(_sent(hm, "spO2"), 0, 100),
                body_temperature=_safe_float(
                    _sent(hm, "temperature"), 20.0, 50.0
                ),
            )

        # Power metrics (multi-channel voltage/current monitoring)
        if telem.HasField("power_metrics"):
            pm = telem.power_metrics
            self._store.update_telemetry(
                node_id,
                power_ch1_voltage=_safe_float(_sent(pm, "ch1_voltage"), 0.0, 1000.0),
                power_ch1_current=_safe_float(_sent(pm, "ch1_current"), -1000.0, 1000.0),
                power_ch2_voltage=_safe_float(_sent(pm, "ch2_voltage"), 0.0, 1000.0),
                power_ch2_current=_safe_float(_sent(pm, "ch2_current"), -1000.0, 1000.0),
                power_ch3_voltage=_safe_float(_sent(pm, "ch3_voltage"), 0.0, 1000.0),
                power_ch3_current=_safe_float(_sent(pm, "ch3_current"), -1000.0, 1000.0),
            )

        # Local device stats (packet counters, noise floor)
        if telem.HasField("local_stats"):
            ls = telem.local_stats
            self._store.update_telemetry(
                node_id,
                device_uptime=_safe_int(_sent(ls, "uptime_seconds"), 0, 2**31),
                num_packets_tx=_safe_int(_sent(ls, "num_packets_tx"), 0, 2**31),
                num_packets_rx=_safe_int(_sent(ls, "num_packets_rx"), 0, 2**31),
                num_packets_rx_bad=_safe_int(_sent(ls, "num_packets_rx_bad"), 0, 2**31),
                num_online_nodes=_safe_int(_sent(ls, "num_online_nodes"), 0, 100000),
                num_total_nodes=_safe_int(_sent(ls, "num_total_nodes"), 0, 100000),
                noise_floor=_safe_float(_sent(ls, "noise_floor"), -200.0, 0.0),
            )

        # Host system metrics (for Linux/Pi-based nodes)
        if telem.HasField("host_metrics"):
            hom = telem.host_metrics
            self._store.update_telemetry(
                node_id,
                host_uptime=_safe_int(_sent(hom, "uptime_seconds"), 0, 2**31),
                host_freemem=_safe_int(_sent(hom, "freemem_bytes"), 0, 2**40),
            )

        self._notify_update(node_id, "telemetry")

    def _handle_neighborinfo(self, node_id: str, payload: bytes) -> None:
        mesh_pb2 = self._proto["mesh_pb2"]
        ni = mesh_pb2.NeighborInfo()
        ni.ParseFromString(payload)

        neighbors = []
        for n in ni.neighbors:
            neighbors.append({
                "node_id": f"!{n.node_id:08x}",
                "snr": float(n.snr),
            })
        self._store.update_neighbors(node_id, neighbors)
        self._notify_update(node_id, "topology", neighbor_count=len(neighbors))

    def _handle_map_report(self, node_id: str, payload: bytes) -> None:
        """Handle MAP_REPORT_APP — self-reported node info broadcast."""
        mqtt_pb2 = self._proto["mqtt_pb2"]
        try:
            report = mqtt_pb2.MapReport()
        except AttributeError:
            return  # MapReport not available in this protobuf version
        report.ParseFromString(payload)

        # Cap untrusted broker-supplied strings — a crafted oversize field
        # would otherwise multiply across thousands of stored nodes.
        def _cap(v: Any, n: int) -> str:
            return (str(v) if v else "")[:n]

        long_name = _cap(getattr(report, "long_name", ""), 40)
        short_name = _cap(getattr(report, "short_name", ""), 8)
        hw_model = _cap(getattr(report, "hw_model", None), 32)
        role = _cap(getattr(report, "role", None), 16)
        firmware_version = _cap(getattr(report, "firmware_version", ""), 32)
        region = _cap(getattr(report, "region", None), 16)
        modem_preset = _cap(getattr(report, "modem_preset", None), 16)
        num_online = _safe_int(getattr(report, "num_online_local_nodes", None), 0, 100000)

        # Extract position from MapReport (latitude_i/longitude_i integer format)
        lat_i = getattr(report, "latitude_i", 0)
        lon_i = getattr(report, "longitude_i", 0)
        if lat_i and lon_i:
            from .base import validate_coordinates
            coords = validate_coordinates(lat_i, lon_i, convert_int=True)
            if coords:
                lat, lon = coords
                alt = getattr(report, "altitude", None)
                self._store.update_position(node_id, lat, lon, altitude=alt)

        self._store.update_nodeinfo(
            node_id,
            long_name=long_name,
            short_name=short_name,
            hw_model=hw_model,
            role=role,
        )
        self._store.update_telemetry(
            node_id,
            firmware_version=firmware_version or None,
            region=region or None,
            modem_preset=modem_preset or None,
            num_online_local_nodes=num_online,
        )
        self._notify_update(node_id, "nodeinfo", long_name=long_name, short_name=short_name)

    def _decode_json(self, payload: bytes, topic: str) -> None:
        """Fallback: try to decode as JSON (when device has JSON MQTT enabled)."""
        try:
            data = json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return

        # JSON format from Meshtastic firmware: `from` is the node the message
        # came from, `sender` the gateway that uplinked it. Without `from` the
        # sender is the only id there is, but that is no hearing of it.
        origin = data.get("from")
        heard = origin not in (None, "")
        node_id = _wire_id(origin if heard else data.get("sender", ""))
        if not self._store._key_ok(node_id):
            return
        if heard:
            self._store.mark_heard(node_id)

        payload_data = data.get("payload", {})
        msg_type = data.get("type", "")

        if msg_type == "position" or "latitude_i" in payload_data:
            lat_i = payload_data.get("latitude_i", 0)
            lon_i = payload_data.get("longitude_i", 0)
            if lat_i and lon_i:
                lat = lat_i / 1e7
                lon = lon_i / 1e7
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    self._store.update_position(
                        node_id, lat, lon,
                        altitude=payload_data.get("altitude"),
                        heard=heard,
                    )

        if msg_type == "nodeinfo":    # firmware sends longname / shortname / hardware
            self._store.update_nodeinfo(
                node_id,
                long_name=payload_data.get("longname") or payload_data.get("long_name", ""),
                short_name=payload_data.get("shortname") or payload_data.get("short_name", ""),
                hw_model=payload_data.get("hardware") or payload_data.get("hw_model", ""),
                heard=heard,
            )
