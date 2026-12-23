"""A telemetry field a node did not send is absent, never a reading of 0.

Protobuf returns 0 for an unset optional field. A temperature-only sensor was
stored with humidity 0 %, 0 hPa and 0 lux, and a node that sent only its
voltage with battery 0 % (found 2026-12-22).
"""
import pytest

telemetry_pb2 = pytest.importorskip("meshtastic.protobuf.telemetry_pb2")

from src.collectors.mqtt_subscriber import MQTTNodeStore, MQTTSubscriber  # noqa: E402


def _node(build, first=None):
    sub = MQTTSubscriber.__new__(MQTTSubscriber)
    sub._store = MQTTNodeStore()
    sub._proto = {"telemetry_pb2": telemetry_pb2}
    sub._notify_update = lambda *a, **k: None
    for fill in filter(None, (first, build)):
        t = telemetry_pb2.Telemetry()
        fill(t)
        sub._handle_telemetry("!0000abcd", t.SerializeToString())
    node = dict(sub._store.get_node("!0000abcd"))
    node.pop("last_seen"), node.pop("id")
    return {k: round(v, 2) for k, v in node.items() if isinstance(v, (int, float))}


def _set(group, **fields):
    def fill(t):
        msg = getattr(t, group)
        msg.SetInParent()
        for k, v in fields.items():
            setattr(msg, k, v)
    return fill


@pytest.mark.parametrize("group, sent, want", [
    ("device_metrics", {"voltage": 3.9}, {"voltage": 3.9}),
    ("environment_metrics", {"temperature": 21.5}, {"temperature": 21.5}),
    ("air_quality_metrics", {"co2": 420}, {"co2": 420}),
    ("health_metrics", {"heart_bpm": 60}, {"heart_bpm": 60}),
    ("power_metrics", {"ch1_voltage": 12.5}, {"power_ch1_voltage": 12.5}),
    ("air_quality_metrics", {"pm25_standard": 9}, {"pm25_standard": 9}),
    ("health_metrics", {"spO2": 98}, {"spo2": 98}),
    ("power_metrics", {"ch2_voltage": 5.0}, {"power_ch2_voltage": 5.0}),
    # sent as 0 is a reading
    ("device_metrics", {"battery_level": 0}, {"battery": 0}),
    ("environment_metrics", {"temperature": 0.0, "wind_speed": 0.0}, {"temperature": 0.0, "wind_speed": 0.0}),
    ("environment_metrics", {}, {}),
])
def test_only_what_was_sent_is_stored(group, sent, want):
    assert _node(_set(group, **sent)) == want


def test_a_partial_report_keeps_the_last_real_reading():
    got = _node(_set("environment_metrics", temperature=22.0),
                first=_set("environment_metrics", temperature=21.0, relative_humidity=64.0))
    assert got == {"temperature": 22.0, "humidity": 64.0}


def test_a_field_without_presence_is_read_as_before():
    """local_stats fields carry no presence bit: 0 cannot be told from unset."""
    got = _node(_set("local_stats", num_packets_tx=7))
    assert got["num_packets_tx"] == 7 and got["num_packets_rx"] == 0


@pytest.mark.parametrize("payload", [
    {"longname": "Hilo Relay", "shortname": "HILO", "hardware": 43},          # firmware's own keys
    {"long_name": "Hilo Relay", "short_name": "HILO", "hw_model": 43},
])
def test_json_nodeinfo_names(payload):
    import json
    sub = MQTTSubscriber.__new__(MQTTSubscriber)
    sub._store = MQTTNodeStore()
    sub._notify_update = lambda *a, **k: None
    sub._decode_json(
                             json.dumps({"from": 0xABCD, "type": "nodeinfo", "payload": payload}).encode(), "msh/US/HI/2/json/LongFast/!0000abcd")
    node = sub._store.get_node("!0000abcd")
    assert (node["name"], node["short_name"], node["hardware"]) == ("Hilo Relay", "HILO", "43")
