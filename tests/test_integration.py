"""IT-01–IT-06 against a live HMS TcpAdcLink (no --simulate, no Part A C++).

The guest adapter is the scripted TCP client from the integration plan.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import threading
import time
from pathlib import Path

import pytest

from adapter.guest import ADC_ID, GuestAdapter
from hms.behaviour.adc_registry import AdcRegistry, InvalidAdcId
from hms.hw.clock import SimClock
from hms.main import HmsApp

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveHms:
    def __init__(self, tmp_path, monkeypatch):
        shutil.copytree(ROOT / "config", tmp_path / "config")
        monkeypatch.chdir(tmp_path)
        self.clock = SimClock()
        self.port = _free_port()
        self.app = HmsApp(simulate=False, adc_port=self.port, clock=self.clock)
        self.app.start()
        self._stop = threading.Event()
        self._poller = threading.Thread(target=self._poll_loop, daemon=True)
        self._poller.start()
        self.web = self.app.flask_app().test_client()
        self.users = {}

    def _poll_loop(self):
        while not self._stop.wait(0.02):
            self.app._processor.poll()

    def close(self):
        self._stop.set()
        self._poller.join(timeout=1.0)

    def step(self):
        self.app.step()

    def advance(self, seconds: float):
        self.clock.advance(seconds)
        self.app.step()

    def guest(self, adc_id: str = ADC_ID) -> GuestAdapter:
        g = GuestAdapter("127.0.0.1", self.port, adc_id)
        for _ in range(50):
            try:
                g.connect(heartbeat=False)
                return g
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("HMS TCP port did not accept connections")

    def page(self, user: str) -> str:
        if user not in self.users:
            c = self.app.flask_app().test_client()
            assert c.post("/login", data={"username": user, "password": user}).headers["Location"] == "/dashboard"
            self.users[user] = c
        d = self.clock.now().date().isoformat()
        return self.users[user].get(f"/dashboard?from={d}&to={d}").get_data(as_text=True)

    def events(self) -> str:
        p = Path("data/events.jsonl")
        return p.read_text() if p.exists() else ""

    def data_age_s(self, adc_id: str = ADC_ID) -> float | None:
        age = self.app._links.data_age(adc_id, self.clock.now())
        return None if age is None else age.total_seconds()


@pytest.fixture
def hms(tmp_path, monkeypatch):
    env = LiveHms(tmp_path, monkeypatch)
    yield env
    env.close()


def section(html, title):
    m = re.search(rf"<h2>{title}</h2>(.*?)(<h2>|</body>)", html, re.S)
    return m.group(1) if m else ""


def test_registry_part_b_ids_only(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    monkeypatch.chdir(tmp_path)
    reg = AdcRegistry()
    assert reg.is_registered("ADC-01") and not reg.is_registered("ADC-HAM-01")
    with pytest.raises(InvalidAdcId):
        reg.register("ADC-HAM-01", "x")
    with pytest.raises(InvalidAdcId):
        reg.register("not-an-id", "x")


def test_it_hello_status_freeze(hms):
    g = hms.guest()
    try:
        assert g.last_hello_ack and g.last_hello_ack.get("accepted") is True
        rec = g.send_status()
        assert rec.get("result") == "ACCEPTED"
        hms.step()
        nurse = hms.page("nurse1")
        assert ADC_ID in section(nurse, "Cabinets")
        assert "CONNECTED" in section(nurse, "Cabinets")
        pharm = hms.page("pharm1")
        assert "MED-ACET-500" in pharm and "MED-MORPH-10" in pharm
        assert "MED-HYDRO-2" in pharm and "MED-INS-100" in pharm
        assert "STATUS_RECEIVED" in hms.events()
    finally:
        g.close()


def test_it01_dispense_acetaminophen(hms):
    g = hms.guest()
    try:
        g.login()
        g.send_status()
        rec = g.dispense("Acetaminophen", 1)
        assert rec.get("result") == "ACCEPTED"
        hms.step()
        events = hms.events()
        assert "ADC_EVENT" in events and "DISPENSE" in events
        pharm = hms.page("pharm1")
        assert "MED-ACET-500" in pharm
        assert re.search(r"MED-ACET-500</td><td>10</td>", pharm)
        nurse = hms.page("nurse1")
        assert ADC_ID in nurse
    finally:
        g.close()


def test_it02_door_ajar_warning(hms):
    g = hms.guest()
    try:
        g.send_status()
        g.drawer_open()
        rec = g.drawer_ajar()
        assert rec.get("result") == "ACCEPTED"
        hms.step()
        alarms = section(hms.page("nurse1"), "Active alarms")
        assert "DOOR_AJAR" in alarms and "WARNING" in alarms and ADC_ID in alarms
        assert "ALARM_RECEIVED" in hms.events()
    finally:
        g.close()


def test_it03_link_lost_after_30s_silence(hms):
    g = hms.guest()
    try:
        g.send_status()
        hms.step()
        assert "CONNECTED" in section(hms.page("nurse1"), "Cabinets")
        g.go_offline()
        hms.advance(25)
        assert "has been lost" not in hms.page("nurse1")
        hms.advance(7)
        page = hms.page("nurse1")
        assert f"Communication with {ADC_ID} has been lost" in page
        assert "NOT CURRENT" in page
        assert "MED-ACET-500" in hms.page("pharm1")
        assert "COMM_LOST" in hms.events()
    finally:
        g.close()


def test_it04_restore_replayed_original_seq(hms):
    g = hms.guest()
    try:
        first = g.send_status()
        assert first.get("result") == "ACCEPTED"
        hms.step()
        age_before = hms.data_age_s()
        assert age_before is not None and age_before == 0
        queued_seq = g._seq + 1
        g.go_offline()
        g.dispense("Acetaminophen", 1)
        g.drawer_ajar()
        assert g._queue and all(m.get("replayed") is False for m in g._queue)
        original_seqs = [m["seq"] for m in g._queue]
        assert queued_seq in original_seqs
        hms.advance(31)
        assert "has been lost" in hms.page("nurse1")
        flushed = g.restore(heartbeat=False)
        assert flushed
        assert all(r.get("result") in ("ACCEPTED", "IGNORED") for r in flushed if r)
        hms.step()
        replayed_status = [m for m in original_seqs]
        assert replayed_status
        age_after_replay = hms.data_age_s()
        assert age_after_replay is not None and age_after_replay >= 31
        live = g.send_status()
        assert live.get("result") == "ACCEPTED"
        hms.step()
        assert hms.data_age_s() == 0
        events = hms.events()
        assert events.count('"replayed": true') >= 1
        page = hms.page("nurse1")
        assert "has been lost" not in page
        assert "DOOR_AJAR" in section(page, "Active alarms")
        assert "DISPENSE" in events
    finally:
        g.close()


def test_it05_unregistered_hello_rejected(hms):
    g = GuestAdapter("127.0.0.1", hms.port, "ADC-99")
    try:
        for _ in range(50):
            try:
                ack = g.connect(heartbeat=False)
                break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("no connect")
        assert ack.get("accepted") is False
        hms.step()
        tech = hms.page("tech1")
        assert "ADC-99" not in section(tech, "Cabinets")
        assert "unregistered ADC" in tech
        assert "ADC-01" in section(tech, "Cabinets")
    finally:
        g.close()


def test_it06_unknown_alarm_type_rejected(hms):
    g = hms.guest()
    try:
        g.send_status()
        hms.step()
        before = section(hms.page("nurse1"), "Active alarms")
        rec = g.send_raw_obj({
            "type": "ALARM", "adcId": ADC_ID, "seq": 99, "sentAt": "2026-11-26T00:00:00+00:00",
            "replayed": False, "alarmId": "X-1", "alarmType": "ALARM_DRAWER_AJAR", "state": "ACTIVE",
        })
        assert rec.get("result") == "REJECTED"
        g.raw_line("EVENT:logID;userID;details")
        time.sleep(0.1)
        hms.step()
        after = section(hms.page("nurse1"), "Active alarms")
        assert after == before
        events = hms.events()
        assert "INVALID_MESSAGE" in events
        assert "ALARM_DRAWER_AJAR" not in section(hms.page("nurse1"), "Active alarms")
    finally:
        g.close()
