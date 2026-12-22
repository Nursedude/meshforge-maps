"""A Meshtastic node is online if it was really heard within firmware's 2 h.

Operator 2026-12-21: "2 hour window for all" maps, Meshtastic nodes only.
Every test drives a public path (collector, aggregator, decoder, server), so
it is judged by what the map would show, not by a constant.
"""

import json
import time

import pytest

from src.collectors import meshtastic_collector as mc
from src.collectors.aggregator import DataAggregator
from src.collectors.base import (
    ONLINE_THRESHOLDS,
    deduplicate_features,
    is_node_online,
    make_feature,
)
from src.collectors.mesh_client_collector import MeshClientCollector
from src.collectors.meshtastic_collector import MeshtasticCollector
from src.collectors.mqtt_subscriber import MQTTNodeStore, MQTTSubscriber
from src.map_server import MapServer
from src.utils.config import MapsConfig
from src.utils.health_scoring import FRESHNESS_THRESHOLDS, NodeHealthScorer

NODE = "!a1b2c3d4"
NUM = 0xA1B2C3D4
GATEWAY = "!0badcafe"
MIN = 60
LAT_I, LON_I = 213000000, -1578000000


def _feature(network="meshtastic", heard=None, node_id=NODE, **props):
    return make_feature(node_id, 21.3, -157.8, network, last_seen=heard, **props)


def _aggregator(**sources):
    """A real aggregator over canned collectors (no network, no MQTT)."""
    class _Canned:
        def __init__(self, features):
            self.fc = {"type": "FeatureCollection", "features": features, "properties": {}}

        def collect(self):
            return self.fc

        def is_cache_hit(self, _data):
            return True

    agg = DataAggregator({
        "enable_meshtastic": False, "enable_reticulum": False,
        "enable_hamclock": False, "enable_aredn": False,
        "enable_meshcore": False, "enable_noaa_alerts": False,
    })
    agg._collectors = {name: _Canned(feats) for name, feats in sources.items()}
    return agg


def _collector(monkeypatch, tmp_path, api=(), live=None, cache=None, meshmap=()):
    """A real MeshtasticCollector with its two network fetches canned."""
    path = tmp_path / "mqtt_nodes.json"
    if cache is not None:
        path.write_text(json.dumps(cache))
    monkeypatch.setattr(mc, "MQTT_CACHE_PATH", path)
    c = MeshtasticCollector(mqtt_store=live)
    monkeypatch.setattr(c, "_fetch_from_local_map",
                        lambda: [c._parse_local_row(n) for n in api])
    monkeypatch.setattr(c, "_fetch_from_meshmap",
                        lambda: [c._parse_meshmap_node(k, v) for k, v in meshmap])
    return c


def _api_node(last_heard):
    """A node this box's radio heard, as its MeshForge map serves it."""
    return {"type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-157.8, 21.3]},
            "properties": {"id": NODE, "name": "Radio", "network": "meshtastic",
                           "source_origin": "local_radio",
                           "last_heard": last_heard}}


def _mqtt_cache(**props):
    """mqtt_nodes.json as MeshForge's get_geojson() writes it."""
    return {"type": "FeatureCollection", "features": [{
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-157.8, 21.3]},
        "properties": {"id": NODE, "name": "N", "network": "meshtastic",
                       "via_mqtt": True, **props},
    }]}


def _only(fc):
    assert len(fc["features"]) == 1
    return fc["features"][0]["properties"]


# --------------------------------------------------------------- the window

class TestWindow:
    def test_window_is_firmware_num_online_secs(self):
        # firmware v2.7.26.54e0d8d src/mesh/NodeDB.cpp:
        #   #define NUM_ONLINE_SECS (60 * 60 * 2)
        for source in ("meshtastic", "mqtt", "mesh_client"):
            assert ONLINE_THRESHOLDS[source] == 60 * 60 * 2 == 7200, source

    @pytest.mark.parametrize("source", ["meshtastic", "mqtt", "mesh_client"])
    def test_edges(self, source):
        assert is_node_online(time.time() - 119 * MIN, source) is True
        assert is_node_online(time.time() - 121 * MIN, source) is False

    def test_other_networks_did_not_move(self):
        assert {k: ONLINE_THRESHOLDS[k] for k in
                ("reticulum", "aredn", "meshcore", "meshmap")} == {
            "reticulum": 1800, "aredn": 3600, "meshcore": 3600, "meshmap": 7200}
        for net, limit in (("reticulum", 30), ("aredn", 60), ("meshcore", 60)):
            assert is_node_online(time.time() - (limit - 1) * MIN, net) is True, net
            assert is_node_online(time.time() - (limit + 1) * MIN, net) is False, net

    def test_every_path_90_min_ago_is_online(self, monkeypatch, tmp_path):
        heard = int(time.time()) - 90 * MIN
        store = MQTTNodeStore()
        store.update_position(NODE, 21.3, -157.8, timestamp=heard)
        for kw in ({"api": [_api_node(heard)]}, {"live": store},
                   {"cache": _mqtt_cache(last_heard=heard, last_seen="1h ago",
                                         is_online=False)}):
            c = _collector(monkeypatch, tmp_path, **kw)
            assert _only(c._fetch())["is_online"] is True, list(kw)
            (tmp_path / "mqtt_nodes.json").unlink(missing_ok=True)

    def test_store_mark_uses_the_same_window(self):
        store = MQTTNodeStore()
        store.update_position("!00000001", 21.3, -157.8, timestamp=int(time.time()) - 90 * MIN)
        store.update_position("!00000002", 21.3, -157.8, timestamp=int(time.time()) - 121 * MIN)
        # a stale node is only marked: it stays on the map
        assert [n["is_online"] for n in store.get_all_nodes()] == [True, False]

    def test_radio_clock_slightly_ahead_is_still_heard(self):
        assert is_node_online(time.time() + 30, "meshtastic") is True
        assert is_node_online(time.time() + 600, "meshtastic") is False
        # control: no tolerance added elsewhere
        for net in ("reticulum", "aredn", "meshcore", "meshmap", ""):
            assert is_node_online(time.time() + 30, net) is False, net


class TestHealth:
    @pytest.mark.parametrize("source", ["meshtastic", "mqtt", "mesh_client"])
    def test_online_node_never_scores_zero_freshness(self, source):
        now = time.time()
        r = NodeHealthScorer().score_node(
            NODE, {"network": "meshtastic", "source": source,
                   "last_seen": now - 119 * MIN}, now=now)
        assert r.components["freshness"]["score"] > 0

    def test_stale_is_twice_the_online_window_for_every_network(self):
        for net, (fresh, stale) in FRESHNESS_THRESHOLDS.items():
            assert stale == 2 * ONLINE_THRESHOLDS[net], net
            assert fresh < ONLINE_THRESHOLDS[net], net

    def test_other_networks_did_not_move(self):
        assert {k: FRESHNESS_THRESHOLDS[k] for k in
                ("reticulum", "aredn", "meshcore", "meshmap")} == {
            "reticulum": (900, 3600), "aredn": (1800, 7200),
            "meshcore": (1800, 7200), "meshmap": (3600, 14400)}

    def test_impossible_time_earns_no_freshness(self):
        now = time.time()
        r = NodeHealthScorer().score_node(
            NODE, {"network": "meshtastic", "last_seen": now * 1000}, now=now)
        assert "freshness" not in r.components


# ------------------------------------------------ F1: no real heard time

class TestF1NoRealHearing:
    @pytest.mark.parametrize("stamp", [None, 0, "future", "ms"])
    def test_mqtt_cache_flag_is_not_trusted(self, monkeypatch, tmp_path, stamp):
        now = time.time()
        stamp = {"future": now + 86400, "ms": now * 1000}.get(stamp, stamp)
        c = _collector(monkeypatch, tmp_path, cache=_mqtt_cache(
            last_heard=stamp, last_seen="0s ago", is_online=True))
        props = _only(c._fetch())
        assert props.get("is_online") is not True
        assert "last_seen" not in props

    def test_mqtt_cache_written_long_ago_is_rejudged(self, monkeypatch, tmp_path):
        c = _collector(monkeypatch, tmp_path, cache=_mqtt_cache(
            last_heard=time.time() - 86400, last_seen="5m ago", is_online=True))
        assert _only(c._fetch())["is_online"] is False

    def test_dead_mesh_client_writer_does_not_pin_nodes_online(self, tmp_path):
        """An unchanged snapshot is not re-parsed; its flag must still age."""
        path = tmp_path / "nodes.geojson"
        heard = time.time() - 60
        path.write_text(json.dumps({
            "type": "FeatureCollection", "updated": "t0", "features": [{
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-157.8, 21.3]},
                "properties": {"node_id": NODE, "last_heard": heard}}]}))
        agg = _aggregator()
        agg._collectors = {"mesh_client": MeshClientCollector(path=str(path), cache_ttl_seconds=0)}
        assert _only(agg.collect_all())["is_online"] is True
        real = time.time
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(time, "time", lambda: real() + 3 * 3600)
            agg.clear_all_caches()
            assert _only(agg.collect_all())["is_online"] is False
            assert _only(agg.collect_source("mesh_client"))["is_online"] is False

    def test_flag_without_a_time_is_unknown_and_input_is_not_mutated(self):
        f = _feature(is_online=True)
        assert "is_online" not in _only(_aggregator(meshtastic=[f]).collect_all())
        assert f["properties"]["is_online"] is True

    def test_other_networks_keep_their_own_flag(self):
        feats = [_feature(net, heard=time.time() - 86400, node_id=net, is_online=True)
                 for net in ("reticulum", "aredn", "meshcore")]
        out = _aggregator(x=feats).collect_all()["features"]
        assert [f["properties"]["is_online"] for f in out] == [True] * 3


# ------------------------------------------------- F2: the freshest wins

class TestF2FreshestHearingWins:
    def test_live_mqtt_beats_an_older_radio_record(self, monkeypatch, tmp_path):
        store = MQTTNodeStore()
        store.update_position(NODE, 21.3, -157.8)
        c = _collector(monkeypatch, tmp_path, live=store,
                       api=[_api_node(int(time.time()) - 86400)])
        props = _only(c._fetch())
        assert props["is_online"] is True
        assert time.time() - props["last_seen"] < 5
        assert props["name"] == "Radio"     # only the hearing moves

    def test_older_record_never_replaces_a_fresher_one(self, monkeypatch, tmp_path):
        heard = int(time.time()) - 60
        c = _collector(monkeypatch, tmp_path, api=[_api_node(heard)],
                       meshmap=[(str(NUM), {"latitude": 21.3, "longitude": -157.8,
                                            "lastMapReport": heard - 86400})])
        assert _only(c._fetch())["last_seen"] == heard

    def test_across_collectors(self):
        now = time.time()
        old = _feature(heard=now - 86400, is_online=False, name="live")
        new = _feature(heard=now - 60, is_online=True, name="snapshot")
        props = _only(_aggregator(meshtastic=[old], mesh_client=[new]).collect_all())
        assert props["is_online"] is True
        assert props["last_seen"] == new["properties"]["last_seen"]
        assert props["name"] == "live"
        assert old["properties"]["is_online"] is False   # collector cache untouched

    @pytest.mark.parametrize("factor", [1000, 2])
    def test_impossible_time_neither_wins_nor_blocks(self, factor):
        now = time.time()
        bad, good = _feature(heard=now * factor), _feature(heard=now - 60)
        for order in ([[bad], [good]], [[good], [bad]]):
            out = deduplicate_features(order)
            assert [f["properties"]["last_seen"] for f in out] == [good["properties"]["last_seen"]]

    def test_other_networks_first_source_still_wins(self):
        now = time.time()
        for net in ("reticulum", "aredn", "meshcore"):
            a, b = _feature(net, heard=now - 5000), _feature(net, heard=now)
            assert deduplicate_features([[a], [b]]) == [a], net


# --------------------------- R6 and its opposite: whose hearing is it?

def _json(sub, **msg):
    sub._decode_json(json.dumps(msg).encode(), "msh/US/2/json/LongFast/" + GATEWAY)


def _pos():
    return {"latitude_i": LAT_I, "longitude_i": LON_I}


class TestR6JsonOrigin:
    def test_position_belongs_to_from_not_the_uplinker(self):
        sub = MQTTSubscriber()
        _json(sub, type="position", sender=GATEWAY, payload=_pos(), **{"from": NUM})
        assert [n["id"] for n in sub.store.get_all_nodes()] == [NODE]
        assert sub.store.get_node(GATEWAY) is None

    def test_uplinking_does_not_refresh_the_gateway(self):
        sub = MQTTSubscriber()
        old = int(time.time()) - 86400
        sub.store.update_position(GATEWAY, 21.4, -157.9, timestamp=old)
        _json(sub, type="nodeinfo", sender=GATEWAY,
              payload={"long_name": "X"}, **{"from": NUM})
        assert sub.store.get_node(GATEWAY)["last_seen"] == old
        assert "name" not in sub.store.get_node(GATEWAY)

    def test_sender_only_message_draws_but_is_no_hearing(self, monkeypatch, tmp_path):
        sub = MQTTSubscriber()
        _json(sub, type="position", sender=NODE, payload=_pos())
        assert sub.store.get_node(NODE) is not None
        c = _collector(monkeypatch, tmp_path, live=sub.store)
        assert "is_online" not in _only(c._fetch())

    @pytest.mark.parametrize("nobody", [0, 0xFFFFFFFF, -5, 1 << 40, "!00000000", "!FFFFFFFF"])
    def test_a_from_that_names_nobody_draws_nothing(self, nobody):
        sub = MQTTSubscriber()
        _json(sub, type="position", sender=GATEWAY, payload=_pos(), **{"from": nobody})
        assert sub.store.node_count == 0
        assert sub.get_stats()["nodes_rejected"] == 1    # witnessed, not silent

    @pytest.mark.parametrize("spelling", [NUM, NODE])
    @pytest.mark.parametrize("kind,payload", [
        ("text", {"text": "hi"}), ("telemetry", {"battery_level": 80}),
        ("neighborinfo", {}), ("text", "hi"), ("position", {})])
    def test_any_json_message_from_a_drawn_node_is_a_hearing(self, spelling, kind, payload):
        sub = MQTTSubscriber()
        sub.store.update_position(NODE, 21.3, -157.8, timestamp=1700000000)
        _json(sub, type=kind, sender=GATEWAY, payload=payload, **{"from": spelling})
        assert time.time() - sub.store.get_node(NODE)["last_seen"] < 5


class TestProtobufOrigin:
    """Real protobuf bytes through the real decoder."""

    @staticmethod
    def _send(sub, num, portnum, payload=b"", encrypted=None):
        mqtt_pb2 = pytest.importorskip("meshtastic.protobuf.mqtt_pb2")
        env = mqtt_pb2.ServiceEnvelope(gateway_id=GATEWAY, channel_id="LongFast")
        setattr(env.packet, "from", num)
        env.packet.id = 7
        if encrypted is not None:
            env.packet.encrypted = encrypted
        else:
            env.packet.decoded.portnum = portnum
            env.packet.decoded.payload = payload
        sub._decode_protobuf(env.SerializeToString(), "msh/US/2/e/LongFast/" + GATEWAY)

    @pytest.mark.parametrize("portnum", [1, 3, 5, 67, 70, 71])
    def test_any_decoded_packet_from_a_drawn_node_is_a_hearing(self, portnum):
        sub = MQTTSubscriber()
        sub.store.update_position(NODE, 21.3, -157.8, timestamp=1700000000)
        self._send(sub, NUM, portnum)
        assert time.time() - sub.store.get_node(NODE)["last_seen"] < 5

    def test_named_neighbour_and_gateway_are_not_heard(self):
        mesh_pb2 = pytest.importorskip("meshtastic.protobuf.mesh_pb2")
        sub = MQTTSubscriber()
        for nid in ("!00000002", GATEWAY):
            sub.store.update_position(nid, 21.3, -157.8, timestamp=1700000000)
        ni = mesh_pb2.NeighborInfo(node_id=NUM)
        ni.neighbors.add(node_id=2, snr=5.0)
        self._send(sub, NUM, 71, ni.SerializeToString())
        assert sub.store.get_node("!00000002")["last_seen"] == 1700000000
        assert sub.store.get_node(GATEWAY)["last_seen"] == 1700000000

    @pytest.mark.parametrize("nobody", [0, 0xFFFFFFFF])
    def test_a_from_that_names_nobody_draws_nothing(self, nobody):
        mesh_pb2 = pytest.importorskip("meshtastic.protobuf.mesh_pb2")
        sub = MQTTSubscriber()
        pos = mesh_pb2.Position(latitude_i=LAT_I, longitude_i=LON_I)
        self._send(sub, nobody, 3, pos.SerializeToString())
        assert sub.store.node_count == 0

    def test_unreadable_packet_is_not_a_hearing(self):
        # firmware NodeDB::updateFrom counts only a decoded packet
        sub = MQTTSubscriber()
        sub.store.update_position(NODE, 21.3, -157.8, timestamp=1700000000)
        self._send(sub, NUM, 0, encrypted=b"\x01\x02\x03")
        assert sub.store.get_node(NODE)["last_seen"] == 1700000000


# ------------------------------------ connectivity state and offline alert

class TestStateAndAlert:
    @pytest.fixture
    def server(self, tmp_path):
        config = MapsConfig(config_path=tmp_path / "settings.json")
        for key in ("enable_meshtastic", "enable_reticulum", "enable_hamclock",
                    "enable_aredn", "enable_meshcore", "enable_noaa_alerts"):
            config.set(key, False)
        s = MapServer(config)
        s._bg_collect_stop.set()       # no timers: each step is called by hand
        s._offline_check_stop.set()
        yield s
        s.stop()

    @staticmethod
    def _collect(server, *features):
        server._aggregator.collect_all = lambda: {"features": list(features)}
        server._bg_collect()

    @staticmethod
    def _alerts(server):
        server._check_offline_nodes()
        return {a["node_id"]: a["threshold"] for a in server._alert_engine.get_alert_history()}

    def test_online_node_is_not_offline_and_does_not_page(self, server):
        now = time.time()
        self._collect(server, _feature(heard=now - 90 * MIN),
                      _feature(heard=now - 121 * MIN, node_id="!00000009"))
        assert self._alerts(server) == {"!00000009": 7200}
        states = server._node_state.get_all_states()
        assert states[NODE] != "offline"
        assert states["!00000009"] == "offline"

    def test_other_networks_still_go_offline_at_one_hour(self, server):
        now = time.time()
        nets = ("reticulum", "aredn", "meshcore")
        self._collect(server, *[_feature(n, heard=now - 61 * MIN, node_id=n) for n in nets],
                      *[_feature(n, heard=now - 59 * MIN, node_id=n + "2") for n in nets])
        assert self._alerts(server) == {n: 3600 for n in nets}

    def test_older_record_does_not_undo_a_live_hearing(self, server):
        from src.utils.event_bus import NodeEvent
        server._handle_heartbeat(NodeEvent.info(NODE))
        self._collect(server, _feature(heard=time.time() - 5 * 3600))
        assert self._alerts(server) == {}

    def test_rereading_an_old_record_does_not_revive_an_offline_node(self, server):
        f = _feature(heard=time.time() - 5 * 3600)
        for _ in range(4):
            self._collect(server, f)
            server._check_offline_nodes()
        self._collect(server, f)
        assert server._node_state.get_all_states()[NODE] == "offline"

    def test_impossible_time_is_no_heartbeat(self, server):
        self._collect(server, _feature(heard=time.time() * 1000))
        assert NODE not in server._node_state.get_all_states()
