"""MAP-H on maps: battery 101 is not a percent, and AREDN neighbors are read from
the format current firmware sends.

LQM_4_26 is the ``lqm`` value of a real hAP on 4.26.10.0 (2026-12-22; it had no
neighbors), with trackers built from the fields that release's lqm.uc writes.
"""
import copy
import html
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.collectors.aredn_collector import AREDNCollector, _lqm_neighbors
from src.collectors.mqtt_subscriber import MQTTSubscriber
from src.tui.tabs.nodes import _batt_cell

PAGE = (Path(__file__).resolve().parents[1] / "web/js/meshforge-maps.js").read_text(encoding="utf-8")
NOW = 4503877

LQM_4_26 = {"enabled": True, "config": {"user_blocks": ""},
            "info": {"start": 79, "now": NOW, "trackers": {}, "distances": {"wlan1": "80467"},
                     "hidden_nodes": [], "total_route_count": 0}}
SYSINFO = {"api_version": "2.0", "node": "AB1CDE-HILL", "lat": 21.3, "lon": -157.8, "gridsquare": "BL11",
           "node_details": {"model": "MikroTik hAP ac3", "firmware_version": "4.26.10.0"},
           "sysinfo": {"uptime": "52 days, 3:05", "loads": [0.08, 0.03, 0.0]}, "meshrf": {}}
RF = {"type": "RF", "hostname": "ab1cde-valley", "snr": 22, "quality": 97, "tx_quality": 96.5,
      "user_blocks": False, "lastseen": NOW, "lat": 21.4, "lon": -157.9}


def _with(*trackers):
    lqm = copy.deepcopy(LQM_4_26)
    lqm["info"]["trackers"] = {f"02:00:00:00:00:{i:02x}": t for i, t in enumerate(trackers)}
    return lqm


def _fetch(lqm, collector=None, **extra):
    c = collector or AREDNCollector(node_targets=["n"], cache_ttl_seconds=0)
    resp = MagicMock()
    resp.read.return_value = json.dumps({**SYSINFO, "lqm": lqm, **extra}).encode()
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    with patch("src.collectors.aredn_collector.urlopen", return_value=resp):
        return c._fetch_from_node("n")


def test_current_firmware_neighbors_become_links():
    _, links = _fetch(_with(RF, {**RF, "type": "DtD", "hostname": "ab1cde-sw", "snr": None},
                            {**RF, "type": "Wireguard", "hostname": "kh6xx-tun"}))
    assert [(li["target"], li["link_type"]) for li in links] == [
        ("ab1cde-valley", "RF"), ("ab1cde-sw", "DTD"), ("kh6xx-tun", "TUN")]
    assert links[0]["snr"] == 22.0 and links[0]["quality"] == 97 and links[0]["tx_quality"] == 96.5
    assert "snr" not in links[1]


def test_a_neighbor_that_left_is_not_a_link():
    """The firmware lists it for 24 h more."""
    names = [n["name"] for n in _lqm_neighbors(_with(
        {**RF, "hostname": "edge", "lastseen": NOW - 120}, {**RF, "hostname": "gone", "lastseen": NOW - 121},
        {**RF, "hostname": "undated", "lastseen": None}))]
    assert names == ["edge", "undated"]


@pytest.mark.parametrize("name", [{"x": 1}, ["x"], 7, None])
def test_an_odd_hostname_never_breaks_the_topology_call(name):
    c = AREDNCollector(node_targets=["n"], cache_ttl_seconds=0)
    c._lqm_links = _fetch(_with({**RF, "hostname": name}, RF), c)[1]
    assert [li["target"] for li in c.get_topology_links()] == ["ab1cde-valley"]


def test_a_blocked_neighbor_is_not_a_link():
    assert _fetch(_with({**RF, "user_blocks": True}))[1] == []


@pytest.mark.parametrize("lqm", [LQM_4_26, None, [], {"enabled": False},
                                 {"enabled": True, "info": {"trackers": []}}])
def test_no_neighbors_is_an_answer(lqm):
    assert _lqm_neighbors(lqm) == []


@pytest.mark.parametrize("lqm", ["x", 5, {"enabled": True}, {"enabled": True, "info": {}},
                                 {"enabled": True, "info": {"trackers": None}}, {"info": {"trackers": ["a"]}}])
def test_an_unreadable_table_is_unknown_and_said_once(lqm, caplog):
    assert _lqm_neighbors(lqm) is None
    c = AREDNCollector(node_targets=["n"], cache_ttl_seconds=0)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            features, links = _fetch(lqm, c)
            assert links == [] and len(features) == 1
        assert len(caplog.records) == 1 and "UNKNOWN" in caplog.text
        _fetch(LQM_4_26, c)
        _fetch(lqm, c)
        assert len(caplog.records) == 2


def test_a_neighbor_joins_the_node_already_on_the_map():
    c = AREDNCollector(node_targets=["n"], cache_ttl_seconds=0)
    c._lqm_links = _fetch(_with(RF), c)[1]
    c._node_coords = {"AB1CDE-HILL": (21.3, -157.8), "AB1CDE-Valley": (21.45, -157.95)}
    (link,) = c.get_topology_links()
    assert link["target"] == "AB1CDE-Valley" and link["target_lat"] == 21.45   # the map's own position wins


def test_a_neighbor_not_on_the_map_uses_the_position_it_reported():
    c = AREDNCollector(node_targets=["n"], cache_ttl_seconds=0)
    c._lqm_links = _fetch(_with(RF), c)[1]
    c._node_coords = {"AB1CDE-HILL": (21.3, -157.8)}
    (link,) = c.get_topology_links()
    assert (link["source_lat"], link["target_lat"], link["target_lon"]) == (21.3, 21.4, -157.9)


def test_model_firmware_and_grid_from_current_firmware():
    p = _fetch(LQM_4_26)[0][0]["properties"]
    assert (p["hardware"], p["firmware"], p["grid_square"]) == ("MikroTik hAP ac3", "4.26.10.0", "BL11")


# --- battery ---------------------------------------------------------------

def test_a_node_that_gets_plugged_in_loses_its_old_percent():
    """101 was refused as out of range, so the last low percent stayed on screen."""
    sub = MQTTSubscriber.__new__(MQTTSubscriber)
    sub._store = MagicMock()
    telem = MagicMock()
    telem.HasField.side_effect = lambda f: f == "device_metrics"
    telem.device_metrics.battery_level = 101
    sub._proto = {"telemetry_pb2": MagicMock(Telemetry=lambda: telem)}
    sub._notify_update = MagicMock()
    sub._handle_telemetry("!a", b"")
    assert sub._store.update_telemetry.call_args.kwargs["battery"] == 101


def test_tui_cell():
    assert [_batt_cell(v) for v in (101, 100, 7, None, "x")] == [
        " PWR/FULL", "     100%", "       7%", "        -", "        -"]


def _js(funcs, expr, tmp_path):
    """Run page functions in node or headless chromium; skip when there is neither."""
    node = shutil.which("node")
    if node:
        f = tmp_path / "t.js"
        f.write_text(funcs + "\nprocess.stdout.write(JSON.stringify(" + expr + "));")
        return json.loads(subprocess.run([node, str(f)], capture_output=True, text=True, timeout=20, check=True).stdout)
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if not chromium:
        pytest.skip("no node and no chromium: page JS not executed")
    f = tmp_path / "t.html"
    f.write_text("<pre id=o></pre><script>" + funcs + "\ndocument.getElementById('o').textContent=JSON.stringify("
                 + expr + ")</script>")
    for n in range(2):   # headless chromium sometimes hangs on a busy box
        try:
            out = subprocess.run([chromium, "--headless", "--disable-gpu", "--no-sandbox", f"--user-data-dir={tmp_path}/p{n}",
                                  "--dump-dom", f.as_uri()], capture_output=True, text=True, timeout=12).stdout
        except subprocess.TimeoutExpired:
            continue
        m = re.search(r'<pre id="o">(.*?)</pre>', out, re.S)
        if m and m.group(1):
            return json.loads(html.unescape(m.group(1)))
    pytest.fail("chromium gave no result twice")


def _fn(name):
    m = re.search(rf"(?ms)^( *)function {name}\(.*?^\1}}$", PAGE)
    assert m, name
    return m.group(0)


def test_the_tui_history_uses_the_cell():
    text = (Path(__file__).resolve().parents[1] / "src/tui/tabs/nodes.py").read_text(encoding="utf-8")
    assert "batt_str = _batt_cell(batt)" in text and "{batt}%" not in text


def test_page_text(tmp_path):
    got = _js(_fn("batteryText"), "[101,100,0,22,-1,null,'<b>'].map(batteryText)", tmp_path)
    assert got == ["Powered or full", "100%", "0%", "22%", "0%", "--", "--"]
    assert "addRow('Battery', batteryText(props.battery), '')" in _fn("buildPopup")
