"""
MeshForge Maps - Meshtastic Data Collector

Collects node data from this box's own radio and the Meshtastic public MQTT broker.
Data sources (in priority order):
  1. This box's MeshForge map (localhost:5000), which reads the local radio
  2. MQTT subscriber cache (mqtt_nodes.json)
  3. Public MQTT broker at mqtt.meshtastic.org (topic: msh/#)

Meshtastic nodes broadcast: POSITION_APP, NODEINFO_APP, NEIGHBORINFO_APP,
TELEMETRY_APP, TRACEROUTE_APP via protobuf over MQTT.
"""

import json
import logging
import re
from http.client import HTTPException
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .base import (
    MESHFORGE_DATA_DIR,
    MESHMAP_SOURCE,
    BaseCollector,
    bounded_read,
    deduplicate_features,
    heard_epoch,
    is_node_online,
    make_feature,
    make_feature_collection,
    validate_coordinates,
    validate_node_id,
)

logger = logging.getLogger(__name__)

# This box's own MeshForge map: the one reader of the local radio.
DEFAULT_LOCAL_MAP_URL = "http://127.0.0.1:5000"
# local_only leaves out other boxes' rows, which can be tens of MB.
LOCAL_MAP_ENDPOINT = "/api/nodes/geojson?preset=local_only"

# The map's words for its radio source (MeshForge utils/map_source_reasons.py).
# Any other word is a radio we cannot vouch for.
REASON_RE = re.compile(r"[a-z0-9_]{1,40}")
LOCAL_READ_REASONS = frozenset({"ok", "no_positions", "no_data"})
LOCAL_BY_DESIGN_REASONS = frozenset(
    {"deferred_to_gateway", "not_configured", "source_disabled"})

# External map data source (aggregated from public MQTT)
MESHMAP_URL = "https://meshmap.net/nodes.json"

# Meshforge MQTT cache location
MQTT_CACHE_PATH = MESHFORGE_DATA_DIR / "mqtt_nodes.json"


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


class MeshtasticCollector(BaseCollector):
    """Collects Meshtastic nodes: local radio, live MQTT, MQTT cache, meshmap.

    The local radio is read through this box's MeshForge map. What came of it
    is in ``health_info["local_source"]``: the other sources can fill the map
    while the local radio is not being read.
    """

    source_name = "meshtastic"

    def __init__(
        self,
        local_map_url: str = DEFAULT_LOCAL_MAP_URL,
        cache_ttl_seconds: int = 900,
        max_retries: int = 0,
        mqtt_store: Optional[Any] = None,
        connection_timeout: float = 10.0,
        source_mode: str = "auto",
    ):
        super().__init__(cache_ttl_seconds, max_retries=max_retries)
        self._local_map_url = str(local_map_url or "").rstrip("/")
        self._mqtt_store = mqtt_store  # MQTTNodeStore instance from mqtt_subscriber
        self._connection_timeout = connection_timeout
        # "auto" = local → MQTT → cache; "mqtt_only" = skip local; "local_only" = local only
        self._source_mode = source_mode
        self._local_source: Dict[str, Any] = (
            {"state": "inactive", "reason": "source_disabled", "nodes": 0}
            if source_mode == "mqtt_only"
            else {"state": "unknown", "reason": "not_read_yet", "nodes": 0})

    def _fetch(self) -> Dict[str, Any]:
        sources: List[List[Dict[str, Any]]] = []

        # Source 1: this box's own radio (skipped in mqtt_only mode)
        if self._source_mode != "mqtt_only":
            sources.append(self._fetch_from_local_map())

        # Skipped in local_only mode: live MQTT subscriber (real-time nodes),
        # the MQTT subscriber cache file, the meshmap.net public API
        if self._source_mode != "local_only":
            sources.append(self._fetch_from_live_mqtt())
            sources.append(self._fetch_from_mqtt_cache())
            sources.append(self._fetch_from_meshmap())

        features = deduplicate_features(sources, allow_no_id=False)
        return make_feature_collection(features, self.source_name)

    def _fetch_from_local_map(self) -> List[Dict[str, Any]]:
        """This box's own radio's nodes, from its own MeshForge map.

        Never meshtasticd's own client port: it speaks protobuf to ONE
        client, so asking it for JSON returns nothing and cuts off whoever is
        connected (on a gateway box, the gateway: MeshForge #17). The map
        already reads the radio by those rules and says why when it does not.
        """
        if not self._local_map_url.startswith(("http://", "https://")):
            return self._local_unread("bad_url", "local_map_url is not http(s)")
        try:
            req = Request(self._local_map_url + LOCAL_MAP_ENDPOINT,
                          headers={"Accept": "application/json"})
            with urlopen(req, timeout=self._connection_timeout) as resp:
                headers = resp.headers
                data = json.loads(bounded_read(resp).decode())
            rows = data.get("features") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                return self._local_unread("bad_reply", "not a FeatureCollection")
            features = [f for f in map(self._parse_local_row, rows) if f]
            state, reason = self._judge_local_map(_as_dict(data.get("properties")), headers)
        except HTTPError as e:
            return self._local_unread(f"http_{e.code}", str(e))
        except (OSError, HTTPException) as e:
            return self._local_unread("no_answer", str(e))
        except Exception as e:  # noqa: BLE001 - whatever this one source sent,
            # the last "ok" must not stand and the other sources must still run
            return self._local_unread("bad_reply", f"{type(e).__name__}: {e}")
        self._set_local_source(state, reason, len(features))
        return features

    @staticmethod
    def _judge_local_map(meta: Dict[str, Any], headers: Any) -> Tuple[str, str]:
        """(state, reason): did this answer come from a radio read just now?

        The map serves its last snapshot at any age, and a stuck one still
        says "ok" inside; only the headers tell its age.
        """
        if meta.get("map_blind") or headers.get("X-Map-Blind"):
            return "unavailable", "map_blind"
        try:
            stale = not (0 <= float(headers.get("X-Snapshot-Age", 0))
                         <= float(headers.get("X-Snapshot-Stale-After", "inf")))
        except ValueError:
            stale = True
        if stale:
            return "unavailable", "map_stale"
        diag = _as_dict(_as_dict(meta.get("source_diagnostics")).get("meshtasticd"))
        reason = diag.get("reason_if_zero")
        if not isinstance(reason, str) or not REASON_RE.fullmatch(reason):
            return "unavailable", "not_stated"
        if reason in LOCAL_BY_DESIGN_REASONS:
            return "inactive", reason
        direct = _as_dict(meta.get("sources")).get("direct_radio")
        if type(direct) is int and direct > 0:
            return "ok", "ok"  # a USB radio, read without meshtasticd
        return ("ok" if reason in LOCAL_READ_REASONS else "unavailable"), reason

    def _local_unread(self, reason: str, detail: str) -> List[Dict[str, Any]]:
        self._set_local_source("unavailable", reason, 0, detail)
        return []

    def _set_local_source(self, state: str, reason: str, nodes: int,
                          detail: str = "") -> None:
        """Record the outcome; log it only when it changes."""
        before = self._local_source
        self._local_source = {"state": state, "reason": reason, "nodes": nodes}
        if (before["state"], before["reason"]) != (state, reason):
            logger.log(
                logging.WARNING if state == "unavailable" else logging.INFO,
                "local radio source: %s (%s), %d nodes%s",
                state, reason, nodes, f": {detail}" if detail else "")

    @property
    def health_info(self) -> Dict[str, Any]:
        # Served without a key on /api/status: words only, never the address.
        return {**super().health_info, "local_source": dict(self._local_source)}

    @staticmethod
    def _parse_local_row(row: Any) -> Optional[Dict[str, Any]]:
        """A MeshForge map row for a node THIS box's radio knows, else None.

        A federated row is another box's node: it keeps that box's
        ``local_radio`` tag and carries a ``last_seen`` of "now". The heard
        time is ``last_heard`` alone; ``last_seen`` is an age text.
        """
        props = _as_dict(_as_dict(row).get("properties"))
        if (props.get("network") != "meshtastic"
                or props.get("source_origin") != "local_radio"
                or props.get("federated") or props.get("federated_from")):
            return None
        node_id = props.get("id")
        if not isinstance(node_id, str) or not validate_node_id(node_id):
            return None
        point = _as_dict(row.get("geometry")).get("coordinates")
        if not isinstance(point, list) or len(point) < 2:
            return None
        heard = heard_epoch(props.get("last_heard"))
        # The map merges a same-name neighbour (any network, Meshtastic too)
        # into this row and keeps the fresher time, which may be the other's.
        if props.get("collapsed") or props.get("alt_ids"):
            heard = None
        role = props.get("role") or None
        hops = props.get("hops_away")
        return make_feature(
            node_id=node_id,
            lat=point[1],
            lon=point[0],
            network="meshtastic",
            name=props.get("name") or node_id,
            node_type="meshtastic_node",
            hardware=props.get("hardware"),
            role=role,
            battery=props.get("battery"),
            voltage=props.get("voltage"),
            snr=props.get("snr"),
            rssi=props.get("rssi"),
            is_online=is_node_online(heard, "meshtastic"),
            is_local=hops == 0 if hops is not None else None,
            is_gateway=role in ("ROUTER", "ROUTER_CLIENT") if role else None,
            is_relay=role in ("ROUTER", "ROUTER_CLIENT", "REPEATER") if role else None,
            hops_away=hops,
            via_mqtt=props.get("via_mqtt"),
            channel_util=props.get("channel_utilization"),
            air_util_tx=props.get("air_util_tx"),
            last_seen=heard,
            altitude=props.get("altitude"),
        )

    def _fetch_from_live_mqtt(self) -> List[Dict[str, Any]]:
        """Get nodes from live MQTT subscriber's in-memory store."""
        if not self._mqtt_store:
            return []
        try:
            nodes = self._mqtt_store.get_all_nodes()
            features = []
            for node in nodes:
                feature = self._parse_mqtt_node(node.get("id", ""), node)
                if feature:
                    features.append(feature)
            logger.debug("Live MQTT returned %d meshtastic nodes", len(features))
            return features
        except Exception as e:
            logger.debug("Live MQTT fetch failed: %s", e)
            return []

    def _fetch_from_mqtt_cache(self) -> List[Dict[str, Any]]:
        """Read cached MQTT node data from meshforge's mqtt_nodes.json."""
        features = []
        if not MQTT_CACHE_PATH.exists():
            return features
        try:
            with open(MQTT_CACHE_PATH, "r") as f:
                data = json.load(f)

            # mqtt_nodes.json may be a GeoJSON FeatureCollection or a dict of nodes
            if data.get("type") == "FeatureCollection":
                for f_item in data.get("features", []):
                    props = f_item.get("properties", {})
                    if props.get("network") == "meshtastic":
                        features.append(self._normalize_cached_feature(f_item))
            elif isinstance(data, dict):
                for node_id, node_data in data.items():
                    feature = self._parse_mqtt_node(node_id, node_data)
                    if feature:
                        features.append(feature)

            logger.debug("MQTT cache returned %d meshtastic nodes", len(features))
        except (json.JSONDecodeError, OSError) as e:
            logger.debug("MQTT cache read failed: %s", e)
        return features

    @staticmethod
    def _normalize_cached_feature(feature: Dict[str, Any]) -> Dict[str, Any]:
        """Judge a feature MeshForge wrote by when the node was heard.

        Its ``is_online`` was judged at write time by another window, and its
        ``last_seen`` is an age text that also counts mentions; the heard time
        is ``last_heard`` (epoch, None = never heard).
        """
        props = dict(feature["properties"])
        heard = heard_epoch(props.get("last_heard", props.get("last_seen")))
        props.pop("last_seen", None)
        props.pop("is_online", None)
        if heard is not None:
            props["last_seen"] = heard
            props["is_online"] = is_node_online(heard, "mqtt")
        return {**feature, "properties": props}

    def _parse_mqtt_node(
        self, node_id: str, node: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Parse a node from MQTT cache format."""
        coords = validate_coordinates(node.get("latitude"), node.get("longitude"))
        if coords is None:
            return None
        lat, lon = coords

        return make_feature(
            node_id=node_id,
            lat=lat,
            lon=lon,
            network="meshtastic",
            name=node.get("name", node_id),
            node_type="meshtastic_node",
            hardware=node.get("hardware", ""),
            role=node.get("role", ""),
            battery=node.get("battery"),
            voltage=node.get("voltage"),
            snr=node.get("snr"),
            is_online=is_node_online(node.get("last_seen"), "mqtt"),
            last_seen=node.get("last_seen"),
            temperature=node.get("temperature"),
            humidity=node.get("humidity"),
            pressure=node.get("pressure"),
            channel_util=node.get("channel_util"),
            air_util_tx=node.get("air_util_tx"),
            altitude=node.get("altitude"),
            # Air quality metrics
            iaq=node.get("iaq"),
            pm25_standard=node.get("pm25_standard"),
            pm100_standard=node.get("pm100_standard"),
            co2=node.get("co2"),
            pm_voc_idx=node.get("pm_voc_idx"),
            pm_nox_idx=node.get("pm_nox_idx"),
            # Health metrics
            heart_bpm=node.get("heart_bpm"),
            spo2=node.get("spo2"),
            body_temperature=node.get("body_temperature"),
            # Weather / environmental (expanded)
            wind_direction=node.get("wind_direction"),
            wind_speed=node.get("wind_speed"),
            wind_gust=node.get("wind_gust"),
            rainfall_1h=node.get("rainfall_1h"),
            rainfall_24h=node.get("rainfall_24h"),
            soil_moisture=node.get("soil_moisture"),
            soil_temperature=node.get("soil_temperature"),
            lux=node.get("lux"),
            uv_lux=node.get("uv_lux"),
            radiation=node.get("radiation"),
            # Power metrics
            power_ch1_voltage=node.get("power_ch1_voltage"),
            power_ch1_current=node.get("power_ch1_current"),
            power_ch2_voltage=node.get("power_ch2_voltage"),
            power_ch2_current=node.get("power_ch2_current"),
            # Device stats
            noise_floor=node.get("noise_floor"),
            num_online_nodes=node.get("num_online_nodes"),
            # Map report fields
            firmware_version=node.get("firmware_version"),
            region=node.get("region"),
            modem_preset=node.get("modem_preset"),
        )

    def _fetch_from_meshmap(self) -> List[Dict[str, Any]]:
        """Fetch aggregated Meshtastic nodes from meshmap.net public API."""
        features = []
        try:
            req = Request(
                MESHMAP_URL,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "MeshForge/1.0",
                },
            )
            with urlopen(req, timeout=15) as resp:
                data = json.loads(bounded_read(resp).decode())

            for num_id, node in data.items():
                feature = self._parse_meshmap_node(num_id, node)
                if feature:
                    features.append(feature)
            if features:
                logger.debug("meshmap.net returned %d meshtastic nodes", len(features))
        except (URLError, OSError, json.JSONDecodeError, ValueError) as e:
            logger.debug("meshmap.net unavailable: %s", e)
        return features

    def _parse_meshmap_node(
        self, num_id: str, node: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Parse a node from meshmap.net nodes.json format."""
        coords = validate_coordinates(
            node.get("latitude"), node.get("longitude"), convert_int=True,
        )
        if coords is None:
            return None
        lat, lon = coords

        # Convert numeric ID to Meshtastic hex format: !3d2a114e
        try:
            hex_id = f"!{int(num_id):08x}"
        except (ValueError, TypeError):
            return None

        last_seen = node.get("lastMapReport")
        return make_feature(
            node_id=hex_id,
            lat=lat,
            lon=lon,
            network="meshtastic",
            name=node.get("longName", node.get("shortName", hex_id)),
            node_type="meshtastic_node",
            hardware=node.get("hwModel", ""),
            role=node.get("role", ""),
            battery=node.get("batteryLevel"),
            voltage=node.get("voltage"),
            channel_util=node.get("chUtil"),
            air_util_tx=node.get("airUtilTx"),
            altitude=node.get("altitude"),
            is_online=is_node_online(last_seen, "meshmap"),
            last_seen=last_seen,
            firmware=node.get("fwVersion", ""),
            region=node.get("region", ""),
            modem_preset=node.get("modemPreset", ""),
            num_online_nodes=node.get("onlineLocalNodes"),
            source=MESHMAP_SOURCE,
        )
