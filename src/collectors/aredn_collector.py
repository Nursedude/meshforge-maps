"""
MeshForge Maps - AREDN Data Collector

Collects node data from AREDN (Amateur Radio Emergency Data Network) mesh.
AREDN runs on repurposed WiFi hardware (Ubiquiti, MikroTik, TP-Link, GL.iNET)
using amateur radio frequencies under FCC Part 97.

Data source: AREDN sysinfo.json API (per-node, on-mesh)
  - Endpoint: http://<nodename>.local.mesh/a/sysinfo
  - Optional flags: ?hosts=1&services=1&lqm=1
  - Returns: node identity, location, system info, link quality

Each AREDN node exposes its own JSON API on the mesh network.
Nodes must be reachable on the local mesh for direct queries.

See: https://docs.arednmesh.org/en/latest/arednHow-toGuides/devtools.html
"""

import json
import logging
import re
import threading
from typing import Any, Dict, List, Optional
from urllib.error import URLError
from urllib.request import Request, urlopen

import time as _time

from .base import (
    MESHFORGE_DATA_DIR,
    UNIFIED_CACHE_PATH,
    BaseCollector,
    bounded_read,
    is_node_online,
    make_feature,
    make_feature_collection,
    point_in_region,
    validate_coordinates,
)

logger = logging.getLogger(__name__)

# Detect whether a target string already includes an explicit port.
# Matches "[::1]:8080" (bracketed IPv6+port) or "host:8080" / "1.2.3.4:8080"
# (non-IPv6 host+port).  Must NOT match bare IPv6 like "::1" or "fe80::1".
_BRACKETED_PORT_RE = re.compile(r"\]:\d+$")          # [::1]:8080
_SIMPLE_PORT_RE = re.compile(r"^[^:\[]+:\d+$")       # host:8080, 1.2.3.4:8080

# MeshForge AREDN cache
AREDN_CACHE_PATH = MESHFORGE_DATA_DIR / "aredn_nodes.json"

# Default AREDN node discovery targets
DEFAULT_AREDN_NODES: List[str] = ["localnode.local.mesh", "10.0.0.1", "localnode"]

# AREDN Worldmap public data URL
AREDN_WORLDMAP_URL = "https://worldmap.arednmesh.org/data/out.csv"


# AREDN's own page calls a neighbor down this long after it was last seen; the
# firmware keeps it in the table for 24 h (partial/local-and-neighbor-devices.ut,
# lqm.uc lastseen_timeout, both 4.26.10.0).
LQM_LIVE_S = 120

_LINK_TYPES = {"WIREGUARD": "TUN"}   # the names this map already draws


def _lqm_neighbors(lqm: Any) -> Optional[List[Dict[str, Any]]]:
    """The live neighbors in a sysinfo ``lqm`` value; None = cannot tell.

    A list is the old format. Current firmware (measured on 4.26.10.0) sends
    ``{"enabled", "config", "info": {"now", "trackers": {mac: {...}}}}``.
    Absent, or LQM off, is an answer: nothing to list.
    """
    if lqm is None:
        return []
    if isinstance(lqm, list):
        return [n for n in lqm if isinstance(n, dict)]
    if not isinstance(lqm, dict):
        return None
    info = lqm.get("info")
    if info is None and lqm.get("enabled") is False:
        return []
    trackers = info.get("trackers") if isinstance(info, dict) else None
    if trackers == []:   # an empty table, as some encoders write it
        return []
    if not isinstance(trackers, dict):
        return None
    now = info.get("now")
    out = []
    for t in trackers.values():
        if not isinstance(t, dict):
            continue
        seen = t.get("lastseen")
        if _is_num(now) and _is_num(seen) and seen + LQM_LIVE_S < now:
            continue
        kind = str(t.get("type") or "").upper()
        out.append({
            "name": t.get("hostname"),
            "blocked": t.get("user_blocks"),
            "snr": t.get("snr"),
            "quality": t.get("quality"),
            "tx_quality": t.get("tx_quality"),
            "type": _LINK_TYPES.get(kind, kind),
            "lat": t.get("lat"),
            "lon": t.get("lon"),
        })
    return out


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class AREDNCollector(BaseCollector):
    """Collects AREDN mesh node data via sysinfo.json API."""

    source_name = "aredn"

    def __init__(
        self,
        node_targets: Optional[List[str]] = None,
        enable_worldmap: bool = True,
        cache_ttl_seconds: int = 900,
        max_retries: int = 0,
        region_bboxes: Optional[List[List[float]]] = None,
        region_polygons: Optional[List[List[List[float]]]] = None,
    ):
        super().__init__(cache_ttl_seconds, max_retries=max_retries)
        self._node_targets = node_targets or list(DEFAULT_AREDN_NODES)
        self._enable_worldmap = enable_worldmap
        self._region_bboxes = region_bboxes
        self._region_polygons = region_polygons
        self._topo_lock = threading.Lock()
        # Topology links from LQM data (source_name -> [{neighbor, snr, quality, ...}])
        self._lqm_links: List[Dict[str, Any]] = []
        # Targets whose last link table could not be read (one warning each)
        self._lqm_unreadable: set = set()
        # Known node coordinates for resolving LQM neighbor positions
        self._node_coords: Dict[str, tuple] = {}  # node_name -> (lat, lon)

    def _fetch(self) -> Dict[str, Any]:
        features: List[Dict[str, Any]] = []
        seen_ids: set = set()
        lqm_links: List[Dict[str, Any]] = []

        # Source 1: Direct AREDN node queries (if on mesh)
        if not self._node_targets:
            logger.debug("AREDN: no node_targets configured, skipping direct queries")
        for target in self._node_targets:
            node_features, links = self._fetch_from_node(target)
            lqm_links.extend(links)
            for f in node_features:
                fid = f["properties"].get("id")
                if fid and fid not in seen_ids:
                    seen_ids.add(fid)
                    features.append(f)

        # Source 2: AREDN worldmap (public data)
        if self._enable_worldmap:
            for f in self._fetch_from_worldmap():
                fid = f["properties"].get("id")
                if fid and fid not in seen_ids:
                    seen_ids.add(fid)
                    features.append(f)

        # Source 3: MeshForge AREDN cache
        cache_features = self._fetch_from_cache()
        for f in cache_features:
            fid = f["properties"].get("id")
            if fid and fid not in seen_ids:
                seen_ids.add(fid)
                features.append(f)

        # Source 3: MeshForge unified node cache (AREDN entries)
        unified = self._fetch_from_unified_cache()
        for f in unified:
            fid = f["properties"].get("id")
            if fid and fid not in seen_ids:
                seen_ids.add(fid)
                features.append(f)

        # Build coordinate lookup for all known nodes
        node_coords: Dict[str, tuple] = {}
        for f in features:
            props = f.get("properties", {})
            geom = f.get("geometry", {})
            coords = geom.get("coordinates", [])
            fid = props.get("id")
            if fid and len(coords) >= 2:
                node_coords[fid] = (coords[1], coords[0])  # lat, lon

        # Swap topology data under lock for thread safety
        with self._topo_lock:
            self._lqm_links = lqm_links
            self._node_coords = node_coords

        return make_feature_collection(features, self.source_name)

    def _fetch_from_node(self, target: str) -> tuple:
        """Query a single AREDN node's sysinfo API with LQM data.

        Validates the HTTP response contains expected AREDN JSON fields
        (node, sysinfo, or meshrf) to confirm this is a real AREDN node
        and not some other HTTP service on the same port.

        Returns (features, lqm_links) tuple.
        """
        features: List[Dict[str, Any]] = []
        links: List[Dict[str, Any]] = []
        # AREDN API runs on port 8080 (not port 80)
        # Detect whether target already has a port; wrap bare IPv6 in brackets
        if _BRACKETED_PORT_RE.search(target) or _SIMPLE_PORT_RE.match(target):
            host = target  # Already has port (e.g. "node:8080", "[::1]:9090")
        elif ":" in target:
            host = f"[{target}]:8080"  # Bare IPv6 — wrap and add port
        else:
            host = f"{target}:8080"  # Hostname or IPv4
        headers = {
            "Accept": "application/json",
            "User-Agent": "MeshForge/1.0",
        }
        # Try new API endpoint first (AREDN 3.25+), fall back to legacy
        endpoints = [
            f"http://{host}/a/sysinfo?lqm=1",
            f"http://{host}/cgi-bin/sysinfo.json?lqm=1",
        ]
        data = None
        last_err = None
        for url in endpoints:
            try:
                req = Request(url, headers=headers)
                with urlopen(req, timeout=5) as resp:
                    data = json.loads(bounded_read(resp).decode())
                break
            except (URLError, OSError, json.JSONDecodeError) as e:
                last_err = e
                continue

        if data is None:
            logger.debug("AREDN node %s unreachable: %s", target, last_err)
            return features, links

        # Validate this is actually an AREDN node response
        if not isinstance(data, dict):
            logger.debug("AREDN node %s: response is not a JSON object", target)
            return features, links
        if not ("node" in data or "sysinfo" in data or "meshrf" in data):
            logger.debug("AREDN node %s: missing expected AREDN fields", target)
            return features, links

        # Parse the queried node itself
        feature = self._parse_sysinfo(data, target)
        if feature:
            features.append(feature)

        # Parse LQM neighbor entries for topology links
        node_name = data.get("node", target)
        neighbors = _lqm_neighbors(data.get("lqm"))
        if neighbors is None:
            # Not "no neighbors": the node sent a table we cannot read.
            if target not in self._lqm_unreadable:
                logger.warning("AREDN node %s: link table not readable, links UNKNOWN", target)
            self._lqm_unreadable.add(target)
        else:
            self._lqm_unreadable.discard(target)
            for neighbor in neighbors:
                link = self._parse_lqm_neighbor(neighbor, node_name)
                if link:
                    links.append(link)

        logger.debug("AREDN node %s returned %d entries", target, len(features))
        return features, links

    def _parse_sysinfo(
        self, data: Dict[str, Any], target: str
    ) -> Optional[Dict[str, Any]]:
        """Parse AREDN sysinfo.json response into a GeoJSON feature."""
        coords = validate_coordinates(data.get("lat"), data.get("lon"))
        if coords is None:
            return None
        lat, lon = coords

        node_name = data.get("node", target)
        # Current firmware nests these; older firmware had them at the top.
        details = data.get("node_details")
        details = details if isinstance(details, dict) else {}
        model = details.get("model") or data.get("model", "")
        firmware = details.get("firmware_version") or data.get("firmware_version", "")
        api_version = data.get("api_version", "")

        # System metrics (with empty-sequence guards)
        sysinfo = data.get("sysinfo", {}) or {}
        uptime = sysinfo.get("uptime", "")
        loads = sysinfo.get("loads", []) or []

        return make_feature(
            node_id=node_name,
            lat=lat,
            lon=lon,
            network="aredn",
            name=node_name,
            node_type="aredn_node",
            hardware=model,
            firmware=firmware,
            api_version=api_version,
            uptime=uptime,
            load_avg=loads[0] if loads else None,
            last_seen=_time.time(),
            is_online=is_node_online(_time.time(), "aredn"),
            grid_square=data.get("gridsquare") or data.get("grid_square", ""),
            description=f"AREDN {model} - {firmware}",
        )

    def _parse_lqm_neighbor(
        self, neighbor: Dict[str, Any], source_node: str
    ) -> Optional[Dict[str, Any]]:
        """Parse an LQM neighbor entry into a topology link.

        AREDN LQM entries contain link quality metrics between nodes:
          - name: neighbor node hostname
          - snr: signal-to-noise ratio (dB)
          - noise: noise floor (dBm)
          - tx_quality: transmit quality percentage (0-100)
          - rx_quality: receive quality percentage (0-100)
          - quality: overall link quality percentage
          - type: link type (RF, DTD, TUN, etc.)
          - blocked: whether the link is blocked by LQM

        Returns a topology link dict suitable for visualization,
        or None if the entry is invalid or blocked.
        """
        name = neighbor.get("name", "")
        if not name or not isinstance(name, str):
            return None

        # Skip blocked links (LQM has decided this link is unusable)
        if neighbor.get("blocked"):
            return None

        # Extract link quality metrics
        snr = neighbor.get("snr")
        noise = neighbor.get("noise")
        quality = neighbor.get("quality")
        tx_quality = neighbor.get("tx_quality")
        rx_quality = neighbor.get("rx_quality")
        link_type = neighbor.get("type", "")

        # Validate SNR if present
        if snr is not None:
            try:
                snr = float(snr)
            except (ValueError, TypeError):
                snr = None

        # Validate quality if present
        if quality is not None:
            try:
                quality = int(quality)
                if not (0 <= quality <= 100):
                    quality = None
            except (ValueError, TypeError):
                quality = None

        link = {
            "source": source_node,
            "target": name,
            "snr": snr,
            "noise": noise,
            "quality": quality,
            "tx_quality": tx_quality,
            "rx_quality": rx_quality,
            "link_type": link_type,
            "network": "aredn",
        }
        coords = validate_coordinates(neighbor.get("lat"), neighbor.get("lon"))
        if coords:
            link["target_lat"], link["target_lon"] = coords
        # Strip None values
        return {k: v for k, v in link.items() if v is not None}

    def get_topology_links(self) -> List[Dict[str, Any]]:
        """Return AREDN topology links with coordinates resolved.

        Enriches LQM link data with source/target coordinates from
        known node positions. Links where both endpoints have known
        coordinates are returned with full positioning data.
        """
        with self._topo_lock:
            lqm_links = list(self._lqm_links)
            node_coords = dict(self._node_coords)

        # The firmware lower-cases neighbor names; the map's ids keep their case.
        by_lower = {str(name).lower(): name for name in node_coords}
        resolved = []
        for link in lqm_links:
            src = link.get("source", "")
            tgt = link.get("target", "")
            tgt = by_lower.get(str(tgt).lower(), tgt)
            link = {**link, "target": tgt}
            src_coords = node_coords.get(src)
            tgt_coords = node_coords.get(tgt)
            if not tgt_coords and "target_lat" in link:   # the node told us where
                tgt_coords = (link["target_lat"], link["target_lon"])
            if src_coords and tgt_coords:
                resolved.append({
                    **link,
                    "source_lat": src_coords[0],
                    "source_lon": src_coords[1],
                    "target_lat": tgt_coords[0],
                    "target_lon": tgt_coords[1],
                })
            else:
                # Include unresolved links without coordinates
                resolved.append(link)
        return resolved

    def _fetch_from_worldmap(self) -> List[Dict[str, Any]]:
        """Fetch AREDN node data from the public AREDN worldmap."""
        import csv
        import io
        features = []
        try:
            req = Request(
                AREDN_WORLDMAP_URL,
                headers={
                    "Accept": "text/csv",
                    "User-Agent": "MeshForge/1.0",
                },
            )
            with urlopen(req, timeout=20) as resp:
                text = bounded_read(resp).decode("utf-8", errors="replace")

            reader = csv.DictReader(io.StringIO(text))
            skipped_oob = 0
            scoped = self._region_bboxes or self._region_polygons
            for row in reader:
                if scoped and not point_in_region(
                    row.get("lat"), row.get("lon"),
                    self._region_bboxes, self._region_polygons,
                ):
                    skipped_oob += 1
                    continue
                feature = self._parse_worldmap_row(row)
                if feature:
                    features.append(feature)
            if scoped and skipped_oob:
                logger.debug("AREDN worldmap: skipped %d rows outside region scope", skipped_oob)
            if features:
                logger.debug("AREDN worldmap returned %d nodes", len(features))
        except (URLError, OSError, ValueError) as e:
            logger.debug("AREDN worldmap unavailable: %s", e)
        return features

    def _parse_worldmap_row(self, row: Dict[str, str]) -> Optional[Dict[str, Any]]:
        """Parse a row from the AREDN worldmap CSV into a GeoJSON feature."""
        node_name = (row.get("node") or "").strip()
        if not node_name:
            return None

        coords = validate_coordinates(row.get("lat"), row.get("lon"))
        if coords is None:
            return None
        lat, lon = coords

        model = row.get("model", "")
        firmware = row.get("firmware_version", "")
        last_seen_val = row.get("last_seen") or None
        if last_seen_val is None:
            # Worldmap only lists active nodes; treat presence as online
            last_seen_val = _time.time()
        is_online_val = is_node_online(last_seen_val, "aredn")

        return make_feature(
            node_id=node_name,
            lat=lat,
            lon=lon,
            network="aredn",
            name=node_name,
            node_type="aredn_node",
            hardware=model,
            firmware=firmware,
            grid_square=row.get("grid_square", ""),
            channel=row.get("channel", ""),
            last_seen=last_seen_val,
            is_online=is_online_val,
            source="aredn_worldmap",
        )

    def _fetch_from_cache(self) -> List[Dict[str, Any]]:
        """Read MeshForge's AREDN node cache."""
        features = []
        if not AREDN_CACHE_PATH.exists():
            return features
        try:
            with open(AREDN_CACHE_PATH, "r") as f:
                data = json.load(f)

            if data.get("type") == "FeatureCollection":
                features = [
                    f
                    for f in data.get("features", [])
                    if f.get("properties", {}).get("network") == "aredn"
                ]
            logger.debug("AREDN cache returned %d nodes", len(features))
        except (json.JSONDecodeError, OSError) as e:
            logger.debug("AREDN cache read failed: %s", e)
        return features

    def _fetch_from_unified_cache(self) -> List[Dict[str, Any]]:
        """Read AREDN nodes from MeshForge's unified node cache."""
        features = []
        unified_path = UNIFIED_CACHE_PATH
        if not unified_path.exists():
            return features
        try:
            with open(unified_path, "r") as f:
                data = json.load(f)
            if data.get("type") == "FeatureCollection":
                features = [
                    f
                    for f in data.get("features", [])
                    if f.get("properties", {}).get("network") == "aredn"
                ]
            logger.debug("Unified cache returned %d AREDN nodes", len(features))
        except (json.JSONDecodeError, OSError) as e:
            logger.debug("Unified cache read failed: %s", e)
        return features
