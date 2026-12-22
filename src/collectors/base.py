"""
MeshForge Maps - Base Collector

Abstract base class for all data source collectors.
Each collector outputs standardized GeoJSON FeatureCollections.
"""

import json
import logging
import math
import re
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

from ..utils.paths import get_data_dir
from ..utils.reconnect import ReconnectStrategy

logger = logging.getLogger(__name__)

# Node IDs must be hex strings, optionally prefixed with '!'
# e.g. "!a1b2c3d4" or "a1b2c3d4" — up to 16 hex chars
NODE_ID_RE = re.compile(r"^!?[0-9a-fA-F]{1,16}$")

# A Meshtastic node is online if it was heard within firmware's own window,
# whichever path it came by: NUM_ONLINE_SECS (60 * 60 * 2), v2.7.26.54e0d8d
# src/mesh/NodeDB.cpp. Operator 2026-12-21.
MESHTASTIC_ONLINE_WINDOW_S = 60 * 60 * 2

# Radio clocks run a little ahead of ours; a heard time further ahead than
# this is not a time a node can have been heard at (milliseconds land there too).
HEARD_FUTURE_SKEW_S = 120

# Per-source online thresholds (seconds since last_seen). The one table: the
# health score, the MQTT store and the node state tracker derive from it.
ONLINE_THRESHOLDS = {
    "meshtastic": MESHTASTIC_ONLINE_WINDOW_S,
    "mqtt": MESHTASTIC_ONLINE_WINDOW_S,         # live broker
    "mesh_client": MESHTASTIC_ONLINE_WINDOW_S,  # meshing_around snapshot (issue #78)
    "reticulum": 1800,    # 30 minutes — infrequent announces
    "aredn": 3600,        # 60 minutes — slow poll scans
    "meshcore": 3600,     # 60 minutes — externally-polled API
    "meshmap": 7200,      # 2 hours — aggregated external source with update delays
}
DEFAULT_ONLINE_THRESHOLD = 900  # 15 minutes

# The sources above that carry Meshtastic nodes on their own hearing.
MESHTASTIC_SOURCES = ("meshtastic", "mqtt", "mesh_client")

# The ``source`` tag of a node taken from meshmap.net.
MESHMAP_SOURCE = "meshmap.net"


def heard_epoch(stamp: Any) -> Optional[float]:
    """*stamp* as an epoch a node can have been heard at, else None.

    None for absent, zero, non-numeric, NaN, or future values.
    """
    if isinstance(stamp, bool):
        return None
    try:
        heard = float(stamp)
    except (ValueError, TypeError, OverflowError):
        return None
    if 0 < heard <= time.time() + HEARD_FUTURE_SKEW_S:
        return heard
    return None


def is_node_online(last_heard: Any, network: str = "") -> Optional[bool]:
    """Determine node online status using per-source thresholds.

    Returns True/False based on age vs. network-specific threshold,
    or None if *last_heard* is missing/zero (unknown status) or the
    network is unrecognised.

    Guards against future timestamps (clock skew or a hostile broker
    forging last_heard = far future to pin nodes "online") by treating
    any negative age as out-of-range. A Meshtastic source is allowed
    HEARD_FUTURE_SKEW_S, or a radio with a fast clock would read offline
    exactly when it was just heard.
    """
    if not last_heard:
        return None
    try:
        age = time.time() - float(last_heard)
    except (ValueError, TypeError, OverflowError):
        return None
    threshold = ONLINE_THRESHOLDS.get(network)
    if threshold is None:
        if not network:
            threshold = DEFAULT_ONLINE_THRESHOLD
        else:
            return None
    earliest = -HEARD_FUTURE_SKEW_S if network in MESHTASTIC_SOURCES else 0
    return earliest <= age < threshold


def judge_online(feature: Dict[str, Any]) -> Dict[str, Any]:
    """A Meshtastic feature with ``is_online`` judged now from ``last_seen``.

    Collectors cache features, so the flag they set ages; and a flag without a
    heard time is no evidence, so it is dropped (unknown). Returns the feature
    itself when nothing changes, a copy otherwise: the input is a cache entry.
    Other networks pass through.
    """
    props = feature.get("properties") or {}
    if props.get("network") != "meshtastic":
        return feature
    source = "meshmap" if props.get("source") == MESHMAP_SOURCE else "meshtastic"
    online = is_node_online(props.get("last_seen"), source)
    if props.get("is_online") is online:
        return feature
    props = {k: v for k, v in props.items() if k != "is_online"}
    if online is not None:
        props["is_online"] = online
    return {**feature, "properties": props}


def _with_fresher_hearing(
    held: Dict[str, Any], other: Dict[str, Any]
) -> Dict[str, Any]:
    """*held*, carrying *other*'s heard time if that one is fresher.

    Only for two records of one Meshtastic node. An impossible time never
    wins and never blocks a valid one.
    """
    props, other_props = held["properties"], other["properties"]
    if not props.get("network") == other_props.get("network") == "meshtastic":
        return held
    heard = heard_epoch(other_props.get("last_seen"))
    if heard is None or heard <= (heard_epoch(props.get("last_seen")) or 0):
        return held
    props = {**props, "last_seen": other_props["last_seen"]}
    if "last_heard" in props:  # mqtt_nodes.json carries both spellings
        props["last_heard"] = props["last_seen"]
    return judge_online({**held, "properties": props})


# Default cap for HTTP bodies read from third-party/public endpoints.
# A compromised mirror or on-path attacker otherwise has no upper bound
# on the memory a single response can consume.
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB


def bounded_read(resp: Any, max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES) -> bytes:
    """Read from an HTTP response with an upper-bound enforced.

    Reads at most ``max_bytes`` bytes plus one sentinel byte so oversized
    responses raise ``ValueError`` instead of being silently truncated.
    """
    data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(
            f"HTTP response exceeded {max_bytes} bytes — refusing to buffer"
        )
    return data


def validate_node_id(node_id: str) -> bool:
    """Validate that a node ID looks like a valid Meshtastic hex ID."""
    return bool(NODE_ID_RE.match(node_id))

# Common data directory and unified cache path (shared across all collectors)
MESHFORGE_DATA_DIR = get_data_dir()
UNIFIED_CACHE_PATH = MESHFORGE_DATA_DIR / "node_cache.json"


def validate_coordinates(
    lat: Any, lon: Any, convert_int: bool = False
) -> Optional[Tuple[float, float]]:
    """Validate and normalize GPS coordinates.

    Handles NaN, Infinity, int-to-float conversion (latitudeI = lat * 1e7),
    and out-of-range values. Returns (lat, lon) tuple or None if invalid.
    """
    if lat is None or lon is None:
        return None

    try:
        # Integer coordinate conversion (Meshtastic latitudeI format)
        if convert_int:
            if isinstance(lat, int) and abs(lat) > 900:
                lat = lat / 1e7
            if isinstance(lon, int) and abs(lon) > 1800:
                lon = lon / 1e7
        lat = float(lat)
        lon = float(lon)
    except (ValueError, TypeError, OverflowError):
        return None

    # Guard against NaN and Infinity
    if math.isnan(lat) or math.isnan(lon):
        return None
    if math.isinf(lat) or math.isinf(lon):
        return None

    # Range check
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None

    # Reject Null Island (0,0) -- common artifact from protobuf schema
    # mismatches or uninitialized GPS data
    if abs(lat) < 0.01 and abs(lon) < 0.01:
        return None

    return (lat, lon)


def normalize_bboxes(bbox: Any) -> Optional[List[List[float]]]:
    """Coerce a REGION_PRESETS bbox value to a list of [s,w,n,e] tuples, or None.

    Accepts single `[s,w,n,e]`, multi `[[s,w,n,e], ...]`, or None (= no scope).
    """
    if not bbox:
        return None
    if isinstance(bbox[0], (int, float)):
        return [list(bbox)]
    return [list(b) for b in bbox if b]


def point_in_bboxes(lat: Any, lon: Any, bboxes: Optional[List[List[float]]]) -> bool:
    """Return True if (lat, lon) falls inside any bbox in the list.

    Pass-through when bboxes is None/empty. Rejects non-numeric coordinates.
    """
    if not bboxes:
        return True
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return False
    for bbox in bboxes:
        if len(bbox) < 4:
            continue
        s, w, n, e = bbox[0], bbox[1], bbox[2], bbox[3]
        if not (s <= lat_f <= n):
            continue
        # w > e means the box crosses the antimeridian (e.g. w=170, e=-150)
        if w <= e:
            if w <= lon_f <= e:
                return True
        else:
            if lon_f >= w or lon_f <= e:
                return True
    return False


def point_in_polygon(lat: Any, lon: Any, polygon: List[List[float]]) -> bool:
    """Ray-cast even-odd point-in-polygon test.

    `polygon` is a list of [lon, lat] pairs forming a ring. The ring may be
    open or closed (first point repeated at the end); both work. Rejects
    non-numeric coordinates and polygons with fewer than 3 vertices.
    """
    if not polygon or len(polygon) < 3:
        return False
    try:
        y = float(lat)
        x = float(lon)
    except (TypeError, ValueError):
        return False
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        try:
            xi, yi = float(polygon[i][0]), float(polygon[i][1])
            xj, yj = float(polygon[j][0]), float(polygon[j][1])
        except (TypeError, ValueError, IndexError):
            return False
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def point_in_polygons(lat: Any, lon: Any, polygons: Optional[List[List[List[float]]]]) -> bool:
    """True if (lat, lon) lies inside any polygon in the list. Pass-through on None/empty."""
    if not polygons:
        return True
    for poly in polygons:
        if point_in_polygon(lat, lon, poly):
            return True
    return False


def point_in_region(
    lat: Any,
    lon: Any,
    bboxes: Optional[List[List[float]]] = None,
    polygons: Optional[List[List[List[float]]]] = None,
) -> bool:
    """True if the point is inside any bbox OR any polygon. Pass-through when both empty."""
    if not bboxes and not polygons:
        return True
    if bboxes and point_in_bboxes(lat, lon, bboxes):
        return True
    if polygons and point_in_polygons(lat, lon, polygons):
        return True
    return False


def make_feature(
    node_id: str,
    lat: float,
    lon: float,
    network: str,
    name: str = "",
    node_type: str = "",
    **extra_props: Any,
) -> Optional[Dict[str, Any]]:
    """Create a standardized GeoJSON Feature for a mesh node.

    Returns None if coordinates are invalid (NaN, Infinity, out of range).
    """
    coords = validate_coordinates(lat, lon)
    if coords is None:
        return None
    lat, lon = coords

    properties = {
        "id": node_id,
        "name": name or node_id,
        "network": network,
        "node_type": node_type,
        "is_online": extra_props.pop("is_online", None),
        "last_seen": extra_props.pop("last_seen", None),
        "hardware": extra_props.pop("hardware", None),
        "role": extra_props.pop("role", None),
        "battery": extra_props.pop("battery", None),
        "snr": extra_props.pop("snr", None),
        "rssi": extra_props.pop("rssi", None),
        "altitude": extra_props.pop("altitude", None),
        "description": extra_props.pop("description", None),
    }
    # Add any remaining extra properties
    properties.update(extra_props)
    # Strip None values
    properties = {k: v for k, v in properties.items() if v is not None}

    return {
        "type": "Feature",
        "geometry": {
            "type": "Point",
            "coordinates": [lon, lat],
        },
        "properties": properties,
    }


def make_link_feature(
    source_id: str,
    target_id: str,
    source_coords: Tuple[float, float],
    target_coords: Tuple[float, float],
    **extra_props: Any,
) -> Dict[str, Any]:
    """Create a GeoJSON Feature with LineString geometry for a network link.

    Coordinates are (lon, lat) pairs as required by GeoJSON.
    """
    properties = {
        "source": source_id,
        "target": target_id,
    }
    properties.update(extra_props)
    properties = {k: v for k, v in properties.items() if v is not None}

    return {
        "type": "Feature",
        "geometry": {
            "type": "LineString",
            "coordinates": [list(source_coords), list(target_coords)],
        },
        "properties": properties,
    }


def make_geometry_feature(
    geometry: Optional[Dict[str, Any]],
    **props: Any,
) -> Dict[str, Any]:
    """Create a GeoJSON Feature with arbitrary geometry (including None).

    Use for Polygon/MultiPolygon alerts, null-geometry metadata features,
    or trajectory LineStrings that don't fit the Point-based make_feature().
    """
    properties = {k: v for k, v in props.items() if v is not None}
    return {
        "type": "Feature",
        "geometry": geometry,
        "properties": properties,
    }


def make_feature_collection(
    features: List[Dict[str, Any]],
    source: str,
    collected_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Wrap features in a GeoJSON FeatureCollection with metadata."""
    if collected_at is None:
        collected_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {
        "type": "FeatureCollection",
        "features": features,
        "properties": {
            "source": source,
            "collected_at": collected_at,
            "node_count": len(features),
        },
    }


def deduplicate_features(
    feature_lists: List[List[Dict[str, Any]]],
    allow_no_id: bool = True,
) -> List[Dict[str, Any]]:
    """Merge multiple feature lists, deduplicating by feature ID.

    Features are deduplicated by their ``properties.id`` field. The first
    occurrence of each ID wins, except that a Meshtastic node keeps its
    freshest heard time from any of them. Features without an ID are included
    unconditionally when *allow_no_id* is True.
    """
    result: List[Dict[str, Any]] = []
    index: Dict[Any, int] = {}
    for features in feature_lists:
        for feature in features:
            if feature is None:
                continue
            fid = feature.get("properties", {}).get("id")
            if fid:
                if fid not in index:
                    index[fid] = len(result)
                    result.append(feature)
                else:
                    at = index[fid]
                    result[at] = _with_fresher_hearing(result[at], feature)
            elif allow_no_id:
                result.append(feature)
    return result


class BaseCollector(ABC):
    """Abstract base for data source collectors.

    Supports retry with exponential backoff before falling back to
    stale cache.
    """

    source_name: str = "unknown"

    # Maximum age of a persistent cache file to consider valid (4 hours)
    _PERSISTENT_CACHE_MAX_STALENESS = 14400

    def __init__(
        self,
        cache_ttl_seconds: int = 900,
        max_retries: int = 0,
        persistent_cache: bool = False,
    ):
        self._cache_lock = threading.Lock()
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_time: float = 0
        self._cache_ttl = cache_ttl_seconds
        self._max_retries = max_retries
        self._last_error: Optional[str] = None
        self._last_error_time: float = 0
        self._last_success_time: float = 0
        self._total_collections: int = 0
        self._total_errors: int = 0
        self._persistent_cache = persistent_cache
        self._persistent_cache_path = (
            get_data_dir() / "cache" / f"{self.source_name}.json"
        )
        if persistent_cache:
            self._load_persistent_cache()

    def _load_persistent_cache(self) -> None:
        """Load cached data from disk on startup if within staleness limit."""
        try:
            path = self._persistent_cache_path
            if not path.exists():
                return
            age = time.time() - path.stat().st_mtime
            if age > self._PERSISTENT_CACHE_MAX_STALENESS:
                logger.debug(
                    "%s: persistent cache too stale (%.0fs)", self.source_name, age,
                )
                return
            with open(path, "r") as f:
                data = json.load(f)
            if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
                logger.debug("%s: invalid persistent cache format", self.source_name)
                return
            with self._cache_lock:
                if self._cache is None:
                    self._cache = data
                    self._cache_time = path.stat().st_mtime
                    logger.info(
                        "%s: loaded persistent cache (%d features, %.0fs old)",
                        self.source_name,
                        len(data.get("features", [])),
                        age,
                    )
        except (json.JSONDecodeError, OSError, ValueError) as e:
            logger.debug("%s: persistent cache load failed: %s", self.source_name, e)

    def _save_persistent_cache(self, data: Dict[str, Any]) -> None:
        """Write cache data to disk for persistence across restarts."""
        try:
            self._persistent_cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._persistent_cache_path, "w") as f:
                json.dump(data, f, default=str)
        except (OSError, TypeError) as e:
            logger.debug("%s: persistent cache save failed: %s", self.source_name, e)

    def collect(self) -> Dict[str, Any]:
        """Collect data, using cache if fresh enough.

        Retries with exponential backoff before falling back to stale cache.
        """
        now = time.time()
        with self._cache_lock:
            if self._cache and (now - self._cache_time) < self._cache_ttl:
                logger.debug("%s: returning cached data", self.source_name)
                return self._cache

        # Retry loop with backoff (single strategy instance preserves escalating delays)
        last_error: Optional[Exception] = None
        attempts = 1 + self._max_retries
        strategy = ReconnectStrategy.for_collector()

        for attempt in range(attempts):
            try:
                data = self._fetch()
                with self._cache_lock:
                    self._cache = data
                    self._cache_time = time.time()
                self._last_success_time = time.time()
                self._total_collections += 1
                if self._persistent_cache:
                    self._save_persistent_cache(data)
                count = len(data.get("features", []))
                if attempt > 0:
                    logger.info(
                        "%s: collected %d nodes (after %d retries)",
                        self.source_name,
                        count,
                        attempt,
                    )
                else:
                    logger.info(
                        "%s: collected %d nodes", self.source_name, count
                    )
                return data
            except Exception as e:
                last_error = e
                if attempt < self._max_retries:
                    delay = strategy.next_delay()
                    logger.debug(
                        "%s: attempt %d failed (%s), retrying in %.1fs",
                        self.source_name,
                        attempt + 1,
                        e,
                        delay,
                    )
                    time.sleep(delay)

        # All attempts failed
        self._last_error = str(last_error) if last_error else "unknown error"
        self._last_error_time = time.time()
        self._total_errors += 1
        logger.error("%s: collection failed: %s", self.source_name, last_error)
        with self._cache_lock:
            if self._cache:
                logger.warning("%s: returning stale cache", self.source_name)
                return self._cache
        return make_feature_collection([], self.source_name)

    @abstractmethod
    def _fetch(self) -> Dict[str, Any]:
        """Fetch fresh data from the source. Returns a GeoJSON FeatureCollection."""
        ...

    @property
    def health_info(self) -> Dict[str, Any]:
        """Return collector health info for status reporting."""
        now = time.time()
        with self._cache_lock:
            has_cache = self._cache is not None
        info: Dict[str, Any] = {
            "source": self.source_name,
            "total_collections": self._total_collections,
            "total_errors": self._total_errors,
            "has_cache": has_cache,
        }
        if self._last_success_time:
            info["last_success_age_seconds"] = int(now - self._last_success_time)
        if self._last_error:
            info["last_error"] = self._last_error
            info["last_error_age_seconds"] = int(now - self._last_error_time)
        return info

    def is_cache_hit(self, data: Dict[str, Any]) -> bool:
        """Check if the given data is the same object as the current cache."""
        with self._cache_lock:
            return self._cache is not None and data is self._cache

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache = None
            self._cache_time = 0
