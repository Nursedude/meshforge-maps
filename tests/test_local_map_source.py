"""Local Meshtastic nodes come from this box's own MeshForge map, never :4403.

meshtasticd's 4403 is a single-client protobuf port: the old HTTP GET there
could never return a node, force-closed whoever was connected, and logged the
failure at DEBUG while /api/status said 0 errors (2026-12-22, moc and moc1).
"""

import http.server
import json
import pathlib
import socket
import threading
import time

import pytest

from src.collectors.aggregator import DataAggregator
from src.collectors.meshtastic_collector import MeshtasticCollector
from src.utils.config import DEFAULT_CONFIG, MapsConfig

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def _row(node_id="!a1b2c3d4", heard=60, **props):
    """A node as MeshForge's /api/nodes/geojson serves it (moc1, 12-22)."""
    base = {
        "id": node_id, "name": "N", "network": "meshtastic", "is_online": False,
        "is_local": False, "via_mqtt": False, "snr": 6.5, "battery": 101,
        "last_seen": "1m ago", "last_heard": int(time.time()) - heard,
        "hardware": "TBEAM", "role": "", "channel_utilization": 3.5,
        "air_util_tx": 1.1, "hops_away": 0, "source_origin": "local_radio",
    }
    base.update(props)
    return {"type": "Feature", "properties": base,
            "geometry": {"type": "Point", "coordinates": [-155.2, 19.4]}}


def _feed(rows, reason="ok", **sources):
    return {"type": "FeatureCollection", "features": rows, "properties": {
        "sources": sources,
        "source_diagnostics": {"meshtasticd": {"reason_if_zero": reason}}}}


@pytest.fixture
def local_map():
    """A real HTTP server standing in for the box's map on :5000."""
    class H(http.server.BaseHTTPRequestHandler):
        body, status, paths, headers_out = b"{}", 200, [], {}

        def do_GET(self):
            self.paths.append(self.path)
            self.send_response(self.status)
            for k, v in self.headers_out.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(self.body)

        def log_message(self, *_a):
            pass

    H.paths = []
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    H.url = f"http://127.0.0.1:{srv.server_port}"
    yield H
    srv.shutdown()
    srv.server_close()


def _collect(url, **kw):
    c = MeshtasticCollector(local_map_url=url, source_mode="local_only", **kw)
    return c, c.collect()["features"]


def _closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_own_radio_nodes_are_shown_with_their_heard_time(local_map):
    local_map.body = json.dumps(_feed([_row(heard=60), _row("!00000002", heard=9000)])).encode()
    c, feats = _collect(local_map.url)
    by_id = {f["properties"]["id"]: f["properties"] for f in feats}
    assert by_id["!a1b2c3d4"]["is_online"] is True
    assert by_id["!00000002"]["is_online"] is False
    p = by_id["!a1b2c3d4"]
    assert abs(time.time() - 60 - p["last_seen"]) < 5
    assert (p["battery"], p["snr"], p["channel_util"], p["hops_away"]) == (101, 6.5, 3.5, 0)
    assert p["is_local"] is True
    assert local_map.paths == ["/api/nodes/geojson?preset=local_only"]
    assert c.health_info["local_source"] == {"state": "ok", "reason": "ok", "nodes": 2}


def test_another_boxs_copies_are_not_local_nodes(local_map):
    # moc 12-22: 280 local_radio rows, all federated, no last_heard, and a
    # numeric last_seen of "now" that would have drawn every one online.
    copy = _row(federated=True, federated_from="peer", last_seen=time.time())
    del copy["properties"]["last_heard"]
    local_map.body = json.dumps(_feed([copy], "deferred_to_gateway")).encode()
    c, feats = _collect(local_map.url)
    assert feats == []
    assert c.health_info["local_source"] == {
        "state": "inactive", "reason": "deferred_to_gateway", "nodes": 0}


@pytest.mark.parametrize("change", [
    {"source_origin": "public_fallback"}, {"network": "meshcore"}, {"id": "nope"}])
def test_other_rows_are_left_out(local_map, change):
    local_map.body = json.dumps(_feed([_row(**change), _row("!00000009")])).encode()
    _c, feats = _collect(local_map.url)
    assert [f["properties"]["id"] for f in feats] == ["!00000009"]


def test_a_text_age_is_never_a_heard_time(local_map):
    row = _row()
    row["properties"]["last_heard"] = None
    local_map.body = json.dumps(_feed([row])).encode()
    _c, feats = _collect(local_map.url)
    assert "is_online" not in feats[0]["properties"]
    assert "last_seen" not in feats[0]["properties"]


@pytest.mark.parametrize("reason", ["unreachable", "collect_timeout", "stale_cached", "new_word"])
def test_a_map_that_cannot_read_its_radio_is_not_ok(local_map, reason):
    local_map.body = json.dumps(_feed([_row()], reason)).encode()
    c, feats = _collect(local_map.url)
    assert len(feats) == 1  # last-known rows keep their own heard time
    assert c.health_info["local_source"] == {
        "state": "unavailable", "reason": reason, "nodes": 1}


def test_a_usb_radio_box_is_ok_without_meshtasticd(local_map):
    local_map.body = json.dumps(_feed([_row()], "unreachable", direct_radio=1)).encode()
    c, _f = _collect(local_map.url)
    assert c.health_info["local_source"]["state"] == "ok"


@pytest.mark.parametrize("body,status,reason", [
    (b"not json", 200, "bad_reply"), (b"[]", 200, "bad_reply"),
    (b'{"features": null}', 200, "bad_reply"), (b"{}", 503, "http_503"),
    (b'{"features": []}', 200, "not_stated"),
    (b'{"features": [], "properties": {"source_diagnostics": []}}', 200, "not_stated"),
    (b'{"features": [3, {"properties": null}, {"properties": {}, "geometry": 1}]}', 200, "not_stated"),
])
def test_a_bad_answer_is_said_out_loud(local_map, body, status, reason):
    local_map.body, local_map.status = body, status
    c, feats = _collect(local_map.url)
    assert feats == []
    assert c.health_info["local_source"] == {
        "state": "unavailable", "reason": reason, "nodes": 0}


def test_no_map_on_this_box_is_said_once_at_warning(caplog):
    url = f"http://127.0.0.1:{_closed_port()}"
    c = MeshtasticCollector(local_map_url=url, source_mode="local_only", cache_ttl_seconds=0)
    with caplog.at_level("INFO"):
        c.collect()
        c.collect()
    assert c.health_info["local_source"] == {
        "state": "unavailable", "reason": "no_answer", "nodes": 0}
    said = [r for r in caplog.records if r.levelname == "WARNING" and "local" in r.getMessage()]
    assert len(said) == 1


def test_reason_never_carries_the_address(local_map):
    # /api/status is served without a key
    c, _f = _collect("http://127.0.0.1:1")
    assert "127.0.0.1" not in json.dumps(c.health_info)


def test_a_url_that_is_not_http_is_refused():
    c, feats = _collect("file:///etc/hostname")
    assert feats == []
    assert c.health_info["local_source"]["reason"] == "bad_url"


def test_mqtt_only_never_asks(local_map, monkeypatch):
    c = MeshtasticCollector(local_map_url=local_map.url, source_mode="mqtt_only")
    monkeypatch.setattr(c, "_fetch_from_meshmap", lambda: [])
    c.collect()
    assert local_map.paths == []
    assert c.health_info["local_source"] == {
        "state": "inactive", "reason": "source_disabled", "nodes": 0}


def test_not_asked_yet_is_not_ok():
    assert MeshtasticCollector().health_info["local_source"]["state"] == "unknown"


def test_nothing_in_src_names_the_radio_client_port():
    assert "meshtasticd_port" not in DEFAULT_CONFIG
    hits = [str(p) for p in SRC.rglob("*.py")
            if ":4403" in p.read_text() or "= 4403" in p.read_text() or ", 4403" in p.read_text()]
    # the proxy only names 4403 to say why it listens on 4404
    assert [h for h in hits if not h.endswith("meshtastic_api_proxy.py")] == []


# ------------------------------------------- review 2026-12-22 (Fable round 1)

@pytest.mark.parametrize("headers,meta,reason", [
    ({"X-Snapshot-Age": "601", "X-Snapshot-Stale-After": "600"}, {}, "map_stale"),
    ({"X-Snapshot-Age": "nan", "X-Snapshot-Stale-After": "600"}, {}, "map_stale"),
    ({"X-Snapshot-Age": "-5", "X-Snapshot-Stale-After": "600"}, {}, "map_stale"),
    ({"X-Map-Blind": "every source dark"}, {}, "map_blind"),
    ({}, {"map_blind": "every source dark"}, "map_blind"),
])
def test_a_map_serving_an_old_answer_is_not_ok(local_map, headers, meta, reason):
    feed = _feed([_row()])
    feed["properties"].update(meta)
    local_map.body, local_map.headers_out = json.dumps(feed).encode(), headers
    c, _f = _collect(local_map.url)
    assert c.health_info["local_source"] == {
        "state": "unavailable", "reason": reason, "nodes": 1}


def test_a_fresh_snapshot_is_ok(local_map):
    local_map.headers_out = {"X-Snapshot-Age": "31.3", "X-Snapshot-Stale-After": "600"}
    local_map.body = json.dumps(_feed([_row()])).encode()
    c, _f = _collect(local_map.url)
    assert c.health_info["local_source"]["state"] == "ok"


HUGE = int("9" * 400)


@pytest.mark.parametrize("spoil", ["lat", "last_heard"])
def test_an_absurd_number_costs_one_value_not_the_layer(local_map, spoil):
    bad = _row("!00000002")
    if spoil == "lat":
        bad["geometry"]["coordinates"][1] = HUGE
    else:
        bad["properties"]["last_heard"] = HUGE
    local_map.body = json.dumps(_feed([bad, _row()])).encode()
    c, feats = _collect(local_map.url)
    by_id = {f["properties"]["id"]: f["properties"] for f in feats}
    assert by_id["!a1b2c3d4"]["is_online"] is True
    assert "is_online" not in by_id.get("!00000002", {})
    assert c.health_info["local_source"]["state"] == "ok"


def _then(local_map, monkeypatch, body=None, url=None):
    """A good read, then a bad one, with another source still answering."""
    local_map.body = json.dumps(_feed([_row()])).encode()
    c = MeshtasticCollector(local_map_url=local_map.url, cache_ttl_seconds=0)
    other = {"type": "Feature", "properties": {"id": "!000000ff", "network": "meshtastic"},
             "geometry": {"type": "Point", "coordinates": [0.1, 0.1]}}
    for name in ("_fetch_from_live_mqtt", "_fetch_from_mqtt_cache"):
        monkeypatch.setattr(c, name, lambda: [])
    monkeypatch.setattr(c, "_fetch_from_meshmap", lambda: [other])
    c.collect()
    assert c.health_info["local_source"]["state"] == "ok"
    if url:
        c._local_map_url = url
    if body:
        local_map.body = body
    return c, [f["properties"]["id"] for f in c.collect()["features"]]


@pytest.mark.parametrize("kw", [{"body": b"[" * 200000}, {"url": "http://[::1"}])
def test_a_failed_local_read_never_keeps_ok_or_stops_other_sources(local_map, monkeypatch, kw):
    c, ids = _then(local_map, monkeypatch, **kw)
    assert ids == ["!000000ff"]
    assert c.health_info["local_source"]["state"] == "unavailable"
    assert c.health_info["total_errors"] == 0


def test_a_merged_rows_hearing_may_be_another_nodes(local_map):
    # MeshForge merges same-name twins; the merged row takes the fresher time
    local_map.body = json.dumps(_feed([
        _row(collapsed=True, networks=["meshtastic", "rns"]),
        _row("!00000002", collapsed=True, networks=["meshtastic"]),
        _row("!00000003", alt_ids=[["meshtastic", "!00000004"]]),
        _row("!00000005")])).encode()
    _c, feats = _collect(local_map.url)
    by_id = {f["properties"]["id"]: f["properties"] for f in feats}
    for merged in ("!a1b2c3d4", "!00000002", "!00000003"):
        assert "is_online" not in by_id[merged] and "last_seen" not in by_id[merged]
    assert by_id["!00000005"]["is_online"] is True


def test_a_numeric_last_seen_is_not_a_hearing(local_map):
    row = _row(last_seen=time.time())
    row["properties"]["last_heard"] = None
    local_map.body = json.dumps(_feed([row])).encode()
    _c, feats = _collect(local_map.url)
    assert "is_online" not in feats[0]["properties"]


def test_reason_is_a_word_not_a_document(local_map):
    local_map.body = json.dumps(_feed([], "<b>" * 2000)).encode()
    c, _f = _collect(local_map.url)
    assert c.health_info["local_source"]["reason"] == "not_stated"


@pytest.mark.parametrize("direct", ["0", True, 0])
def test_only_a_count_says_the_usb_radio_was_read(local_map, direct):
    local_map.body = json.dumps(_feed([], "unreachable", direct_radio=direct)).encode()
    c, _f = _collect(local_map.url)
    assert c.health_info["local_source"]["state"] == "unavailable"


def test_the_gateway_owning_the_radio_outranks_a_usb_count(local_map):
    local_map.body = json.dumps(_feed([], "deferred_to_gateway", direct_radio=3)).encode()
    c, _f = _collect(local_map.url)
    assert c.health_info["local_source"]["state"] == "inactive"


def test_the_configured_map_reaches_the_status_surface(local_map):
    """Drives the aggregator: dead wiring there must fail here."""
    local_map.body = json.dumps(_feed([_row()])).encode()
    off = {k: False for k in DEFAULT_CONFIG if k.startswith("enable_")}
    agg = DataAggregator({**off, "enable_meshtastic": True, "local_map_url": local_map.url,
                          "meshtastic_source": "local_only"})
    try:
        fc = agg.collect_all()
        assert [f["properties"]["id"] for f in fc["features"]] == ["!a1b2c3d4"]
        assert agg.get_source_health()["meshtastic"]["local_source"] == {
            "state": "ok", "reason": "ok", "nodes": 1}
    finally:
        agg.shutdown()


def test_the_page_draws_the_note():
    web = SRC.parent / "web"
    js = (web / "js" / "meshforge-maps.js").read_text()
    assert 'id="localRadioNote"' in (web / "meshforge_maps.html").read_text()
    assert "renderLocalRadioNote(status);" in js
    assert js.count("renderLocalRadioNote(null);") == 2  # HTTP error, no answer


@pytest.mark.parametrize("host,warned", [("192.0.2.7", True), ("localhost", False)])
def test_a_retired_remote_radio_setting_is_said(tmp_path, caplog, host, warned):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"meshtasticd_host": host, "meshtasticd_port": 4403}))
    with caplog.at_level("WARNING"):
        cfg = MapsConfig(config_path=path)
    assert cfg.get("local_map_url") == DEFAULT_CONFIG["local_map_url"]
    assert any("meshtasticd_host" in r.getMessage() for r in caplog.records) is warned
