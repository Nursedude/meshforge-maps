"""The public Meshtastic broker is spoken to over TLS, and says so when it is not.

8883 on mqtt.meshtastic.org answers with a valid certificate (2026-12-22).
Saved settings hold the old plaintext default as if someone had chosen it.
"""

import json
import socket
import ssl
from urllib.request import urlopen

import pytest

from src.collectors.aggregator import DataAggregator, _resolve_broker_specs
from src.collectors.mqtt_subscriber import MQTTSubscriber
from src.map_server import MapServer, mqtt_live_state
from src.utils.config import DEFAULT_CONFIG, MapsConfig

PUBLIC = "mqtt.meshtastic.org"


def _spec(**kw):
    base = {"mqtt_broker": PUBLIC, "mqtt_port": 1883, "mqtt_use_tls": False}
    return _resolve_broker_specs({**base, **kw})[0]


class TestPublicBrokerIsEncrypted:
    @pytest.mark.parametrize("host", [PUBLIC, "MQTT.Meshtastic.org", PUBLIC + "."])
    @pytest.mark.parametrize("port,tls", [(1883, False), (1883, True), (8883, False), (8883, True)])
    def test_scalar(self, host, port, tls):
        s = _spec(mqtt_broker=host, mqtt_port=port, mqtt_use_tls=tls)
        assert (s["port"], s["use_tls"]) == (8883, True)

    def test_list_entry(self):
        s = _resolve_broker_specs({"mqtt_brokers": [{"broker": PUBLIC}, {"broker": "lan.example"}]})
        assert [(x["port"], x["use_tls"]) for x in s] == [(8883, True), (1883, False)]

    @pytest.mark.parametrize("host", ["lan.example", "xmqtt.meshtastic.org", "mqtt.meshtastic.org.evil.example"])
    def test_a_private_broker_is_left_alone(self, host):
        s = _spec(mqtt_broker=host)
        assert (s["port"], s["use_tls"]) == (1883, False)

    def test_an_unusual_port_is_left_alone(self):
        assert _spec(mqtt_port=1884)["port"] == 1884


class TestConfigShowsWhatIsUsed:
    def _load(self, tmp_path, **saved):
        path = tmp_path / "settings.json"
        path.write_text(json.dumps(saved))
        return MapsConfig(config_path=path)

    def test_the_saved_old_default_is_upgraded(self, tmp_path):
        cfg = self._load(tmp_path, mqtt_broker=PUBLIC, mqtt_port=1883, mqtt_use_tls=False)
        assert (cfg.get("mqtt_port"), cfg.get("mqtt_use_tls")) == (8883, True)

    def test_no_settings_file(self, tmp_path):
        cfg = MapsConfig(config_path=tmp_path / "none.json")
        assert (cfg.get("mqtt_port"), cfg.get("mqtt_use_tls")) == (8883, True)

    def test_a_private_broker_without_a_port_keeps_plain_1883(self, tmp_path):
        cfg = self._load(tmp_path, mqtt_broker="lan.example")
        assert (cfg.get("mqtt_port"), cfg.get("mqtt_use_tls")) == (1883, False)
        assert DEFAULT_CONFIG["mqtt_port"] == 1883

    def test_an_update_cannot_put_it_back_in_the_clear(self, tmp_path):
        cfg = MapsConfig(config_path=tmp_path / "none.json")
        cfg.update({"mqtt_port": 1883, "mqtt_use_tls": False})
        assert (cfg.get("mqtt_port"), cfg.get("mqtt_use_tls")) == (8883, True)

    def test_moving_to_a_private_broker_keeps_the_given_port(self, tmp_path):
        cfg = MapsConfig(config_path=tmp_path / "none.json")
        cfg.update({"mqtt_broker": "lan.example", "mqtt_port": 1883, "mqtt_use_tls": False})
        assert (cfg.get("mqtt_port"), cfg.get("mqtt_use_tls")) == (1883, False)


    def test_moving_to_a_private_broker_alone_gets_the_plain_defaults(self, tmp_path):
        cfg = MapsConfig(config_path=tmp_path / "none.json")
        cfg.update({"mqtt_broker": "lan.example"})
        assert (cfg.get("mqtt_port"), cfg.get("mqtt_use_tls")) == (1883, False)

    def test_moving_between_private_brokers_keeps_tls(self, tmp_path):
        cfg = self._load(tmp_path, mqtt_broker="a.example", mqtt_port=8883, mqtt_use_tls=True)
        cfg.update({"mqtt_broker": "b.example"})
        assert (cfg.get("mqtt_port"), cfg.get("mqtt_use_tls")) == (8883, True)


class _Client:
    """paho's surface that start() uses; records whether it ever connected."""
    fail_tls, made = False, []

    def __init__(self, *_a):
        self.tls, self.connected = False, False
        _Client.made.append(self)

    def username_pw_set(self, *_a):
        pass

    def tls_set(self, **kw):
        self.tls_kw = kw
        if self.fail_tls:
            raise OSError("no CA bundle")
        self.tls = True

    def connect(self, *_a, **_k):
        self.connected = True

    def subscribe(self, *_a):
        pass


def _subscriber(monkeypatch, tls=True, fail=False):
    _Client.made, _Client.fail_tls = [], fail
    s = MQTTSubscriber(broker="b.example", port=8883, username="u", password="p", tls=tls)
    monkeypatch.setattr(s, "_mqtt_mod", type("M", (), {"Client": _Client}))
    monkeypatch.setattr(s, "_api_version", None)
    monkeypatch.setattr(s, "_run_loop", lambda: None)
    return s


class TestNeverSilentlyPlaintext:
    def test_a_tls_failure_stops_the_connection(self, monkeypatch):
        s = _subscriber(monkeypatch, fail=True)
        assert s.start() is False
        assert not s._running.is_set()
        assert s.link_status() == {"connected": False, "tls": True, "last_error": "tls_setup_failed"}

    def test_tls_is_set(self, monkeypatch):
        s = _subscriber(monkeypatch)
        assert s.start() is True
        assert _Client.made[0].tls is True
        # the certificate is checked, not just the traffic scrambled
        assert _Client.made[0].tls_kw["cert_reqs"] == ssl.CERT_REQUIRED


class _Reason:
    def __init__(self, failure):
        self.is_failure = failure

    def __str__(self):
        return "Not authorized" if self.is_failure else "Success"


class TestConnectedMeansConnected:
    @pytest.mark.parametrize("rc", [5, _Reason(True)])
    def test_a_refusal_is_not_connected(self, rc):
        s = MQTTSubscriber(broker="b.example", tls=True)
        s._on_connect(_Client(), None, None, rc)
        assert s.link_status() == {"connected": False, "tls": True, "last_error": "refused"}

    @pytest.mark.parametrize("rc", [0, _Reason(False)])
    def test_success_clears_the_last_error(self, rc):
        s = MQTTSubscriber(broker="b.example", tls=True)
        s._on_connect(_Client(), None, None, 5)
        s._on_connect(_Client(), None, None, rc)
        assert s.link_status() == {"connected": True, "tls": True, "last_error": None}

    @pytest.mark.parametrize("exc,word", [
        (ConnectionRefusedError(), "no_answer"), (TimeoutError(), "no_answer"),
        (ssl.SSLCertVerificationError("bad"), "bad_certificate"),
        (ssl.SSLError("x"), "tls_failed")])
    def test_the_loop_says_why(self, monkeypatch, exc, word):
        s = MQTTSubscriber(broker="b.example", tls=True)
        monkeypatch.setattr("src.collectors.mqtt_subscriber.socket.create_connection",
                            lambda *_a, **_k: (_ for _ in ()).throw(exc))
        monkeypatch.setattr(s._stop_event, "wait", lambda _d: s._stop_event.set())
        s._running.set()
        s._run_loop()
        assert s.link_status()["last_error"] == word

    @pytest.mark.parametrize("running,connected,state", [
        (True, True, "connected"), (True, False, "disconnected"), (False, False, "stopped")])
    def test_status_word(self, running, connected, state):
        assert mqtt_live_state({"running": running, "connected": connected}) == state

    def test_status_lists_encryption_per_broker(self, monkeypatch):
        monkeypatch.setattr(MQTTSubscriber, "start", lambda self: True)
        off = {k: False for k in DEFAULT_CONFIG if k.startswith("enable_")}
        agg = DataAggregator({**off, "enable_meshtastic": True, "mqtt_broker": PUBLIC})
        try:
            (row,) = agg.mqtt_broker_status()
            assert (row["port"], row["tls"], row["connected"], row["last_error"]) == (8883, True, False, None)
        finally:
            agg.shutdown()

    def test_a_topic_the_client_rejects_is_not_connected(self, monkeypatch):
        """on_connect marks it connected, then subscribe() raises out of the loop."""
        class Rejects(_Client):
            def subscribe(self, *_a):
                raise ValueError("Invalid subscription filter.")

            def loop_forever(self):
                s._on_connect(self, None, None, 0)

        s = MQTTSubscriber(broker="b.example", topic="msh/US/#/2/e/#", tls=True)
        s._client = Rejects()
        monkeypatch.setattr("src.collectors.mqtt_subscriber.socket.create_connection",
                            lambda *_a, **_k: socket.socket())
        monkeypatch.setattr(s._stop_event, "wait", lambda _d: s._stop_event.set())
        s._running.set()
        s._run_loop()
        assert s.link_status() == {"connected": False, "tls": True, "last_error": "client_error"}

    def test_losing_the_link_says_so(self):
        s = MQTTSubscriber(broker="b.example", tls=True)
        s._running.set()
        s._on_connect(_Client(), None, None, 0)
        s._on_disconnect(None, None, None)
        assert s.link_status()["last_error"] == "connection_lost"
        s._on_connect_fail(None, None)
        assert s.link_status() == {"connected": False, "tls": True, "last_error": "no_answer"}

    def test_the_status_page_says_trying_is_not_connected(self, monkeypatch, tmp_path):
        monkeypatch.setattr(MQTTSubscriber, "start", lambda self: self._running.set() or True)
        cfg = MapsConfig(config_path=tmp_path / "s.json")
        for k in DEFAULT_CONFIG:
            if k.startswith("enable_"):
                cfg.set(k, k == "enable_meshtastic")
        cfg.set("http_port", 18970)
        srv = MapServer(cfg)
        assert srv.start()
        try:
            with urlopen(f"http://127.0.0.1:{srv.port}/api/status", timeout=10) as r:
                d = json.load(r)
            assert d["mqtt_live"] == "disconnected"
            assert d["mqtt_brokers"][0]["tls"] is True and d["mqtt_brokers"][0]["connected"] is False
        finally:
            srv.stop()


def test_the_suite_is_offline():
    with pytest.raises(socket.gaierror):
        socket.create_connection((PUBLIC, 8883), timeout=5)
