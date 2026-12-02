"""JSON-lines guest that models Part A ADC behaviour on Part B's TCP contract.

Does not import Part A C++ modules. Assigns seq, stamps sentAt, emits STATUS every
5 s while the socket is up, and on flush sets replayed:true with the original seq.
"""
from __future__ import annotations

import json
import queue
import socket
import threading
import time
from datetime import datetime, timezone

PROTOCOL_VERSION = "1.0"
ADC_ID = "ADC-01"
STATUS_PERIOD_S = 5.0
RECEIPT_WAIT_S = 2.0
LOCAL_LOW_STOCK = 10

# Drawers 1–4 as in Part A. HMS medIds from the integration plan.
MEDS = {
    1: {"medId": "MED-MORPH-10", "name": "Morphine"},
    2: {"medId": "MED-HYDRO-2", "name": "Hydromorphone"},
    3: {"medId": "MED-ACET-500", "name": "Acetaminophen"},
    4: {"medId": "MED-INS-100", "name": "Insulin"},
}

_MED_BY_ID = {v["medId"]: k for k, v in MEDS.items()}
_MED_BY_NAME = {v["name"].lower(): k for k, v in MEDS.items()}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class GuestAdapter:
    def __init__(self, host: str = "127.0.0.1", port: int = 5050, adc_id: str = ADC_ID):
        self.host, self.port, self.adc_id = host, port, adc_id
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._incoming: queue.Queue[dict] = queue.Queue()
        self._seq = 0
        self._online = False
        self._reader_stop = threading.Event()
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._queue: list[dict] = []
        self.inventory = {m["medId"]: 20 for m in MEDS.values()}
        self.inventory["MED-ACET-500"] = 11
        self.health_overall = "OK"
        self.door = "CLOSED"
        self.faults: list[str] = []
        self._alarms: dict[str, str] = {}
        self._next_alarm = 1
        self.last_hello_ack: dict | None = None
        self.last_receipt: dict | None = None
        self.log: list[str] = []

    def connect(self, heartbeat: bool = False) -> dict:
        self.close()
        sock = socket.create_connection((self.host, self.port), timeout=RECEIPT_WAIT_S)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(0.2)
        self._sock = sock
        self._reader_stop.clear()
        threading.Thread(target=self._read_loop, daemon=True).start()
        self._online = True
        ack = self._hello()
        self.last_hello_ack = ack
        if not ack or not ack.get("accepted"):
            self._online = False
            return ack or {"type": "HELLO_ACK", "adcId": self.adc_id, "accepted": False}
        if heartbeat:
            self.start_heartbeat()
        return ack

    def close(self) -> None:
        self.stop_heartbeat()
        self._online = False
        self._reader_stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def start_heartbeat(self) -> None:
        self.stop_heartbeat()
        self._heartbeat_stop.clear()
        t = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._heartbeat_thread = t
        t.start()

    def stop_heartbeat(self) -> None:
        self._heartbeat_stop.set()
        t = self._heartbeat_thread
        self._heartbeat_thread = None
        if t is not None:
            t.join(timeout=1.0)

    def go_offline(self) -> None:
        """Drop the TCP link; later sends are queued (Part A Offline)."""
        self.stop_heartbeat()
        self._online = False
        self._reader_stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._note("offline")

    def restore(self, heartbeat: bool = False) -> list[dict]:
        """Reconnect, HELLO, flush the offline queue with replayed:true and original seq."""
        ack = self.connect(heartbeat=False)
        flushed = []
        if not ack.get("accepted"):
            return flushed
        with self._lock:
            pending = list(self._queue)
            self._queue.clear()
        for msg in pending:
            replay = dict(msg)
            replay["replayed"] = True
            replay["sentAt"] = _utc_iso()
            flushed.append(self._transact(replay, expect="RECEIPT"))
        if heartbeat:
            self.start_heartbeat()
        return flushed

    def send_status(self) -> dict | None:
        return self._emit(self._status_body())

    def login(self, user: str = "nurseA") -> dict | None:
        return self._emit({"type": "EVENT", "eventType": "LOGIN", "details": {"user": user}})

    def dispense(self, med: str = "MED-ACET-500", qty: int = 1, user: str = "nurseA") -> dict | None:
        med_id = self._resolve_med(med)
        with self._lock:
            self.inventory[med_id] = max(0, self.inventory.get(med_id, 0) - qty)
            new_qty = self.inventory[med_id]
        receipt = self._emit({
            "type": "EVENT", "eventType": "DISPENSE",
            "details": {"medId": med_id, "qty": qty, "user": user, "remaining": new_qty},
        })
        self._emit({"type": "EVENT", "eventType": "INVENTORY_UPDATE", "details": {"medId": med_id, "qty": new_qty}})
        self.send_status()
        self._maybe_low_stock(med_id)
        return receipt

    def drawer_open(self, drawer: int = 3) -> dict | None:
        with self._lock:
            self.door = "OPEN"
        return self._emit({"type": "EVENT", "eventType": "DRAWER_OPEN", "details": {"drawer": drawer}})

    def drawer_ajar(self) -> dict | None:
        """Part A ALARM_DRAWER_AJAR after local >30 s open — mapped to DOOR_AJAR."""
        with self._lock:
            self.door = "AJAR"
            self.health_overall = "WARNING" if self.health_overall == "OK" else self.health_overall
        rec = self._raise_alarm("DOOR_AJAR")
        self.send_status()
        return rec

    def unauthorized(self) -> dict | None:
        self._emit({"type": "EVENT", "eventType": "UNAUTHORIZED", "details": {"reason": "3 failed logins"}})
        return self._raise_alarm("UNAUTHORIZED_ACCESS")

    def jam(self, kind: str = "HARDWARE_FAULT") -> dict | None:
        with self._lock:
            self.health_overall = "FAULT"
            if "JAM" not in self.faults:
                self.faults.append("JAM")
        rec = self._raise_alarm(kind)
        self.send_status()
        return rec

    def mode_switch(self, mode: str = "Offline") -> dict | None:
        return self._emit({"type": "EVENT", "eventType": "MODE_SWITCH", "details": {"mode": mode}})

    def session_timeout(self) -> dict | None:
        return self._emit({"type": "EVENT", "eventType": "SESSION_TIMEOUT", "details": {"timeoutS": 45}})

    def raw_line(self, text: str) -> None:
        """Put a non-contract string on the wire (IT-06). No seq assignment."""
        if not self._sock:
            raise RuntimeError("not connected")
        self._sock.sendall(text.encode("utf-8") + b"\n")

    def send_raw_obj(self, obj: dict) -> dict | None:
        return self._transact(obj, expect="RECEIPT" if obj.get("type") != "HELLO" else "HELLO_ACK")

    def _hello(self) -> dict:
        body = {
            "type": "HELLO", "adcId": self.adc_id, "seq": 0, "sentAt": _utc_iso(),
            "protocolVersion": PROTOCOL_VERSION, "replayed": False,
        }
        return self._transact(body, expect="HELLO_ACK") or {}

    def _status_body(self) -> dict:
        with self._lock:
            inv = [{"medId": m["medId"], "qty": self.inventory[m["medId"]]} for m in MEDS.values()]
            health = {
                "overall": self.health_overall, "door": self.door,
                "temperatureC": 21.5, "power": "MAINS", "faults": list(self.faults),
            }
        return {"type": "STATUS", "inventory": inv, "health": health}

    def _raise_alarm(self, alarm_type: str, state: str = "ACTIVE") -> dict | None:
        with self._lock:
            aid = f"{self.adc_id}-A{self._next_alarm}"
            self._next_alarm += 1
            if state == "ACTIVE":
                self._alarms[aid] = alarm_type
        return self._emit({"type": "ALARM", "alarmId": aid, "alarmType": alarm_type, "state": state})

    def _maybe_low_stock(self, med_id: str) -> None:
        with self._lock:
            qty = self.inventory.get(med_id, 0)
            already = any(t == "LOW_STOCK" for t in self._alarms.values())
        if qty < LOCAL_LOW_STOCK and not already:
            self._raise_alarm("LOW_STOCK")
            self.send_status()

    def _emit(self, body: dict) -> dict | None:
        with self._lock:
            self._seq += 1
            seq = self._seq
        msg = {"adcId": self.adc_id, "seq": seq, "sentAt": _utc_iso(), "replayed": False, **body}
        if not self._online or self._sock is None:
            with self._lock:
                self._queue.append(msg)
            self._note(f"queued seq={seq} {body.get('type')}")
            return None
        reply = self._transact(msg, expect="RECEIPT")
        if reply is None:
            with self._lock:
                self._queue.append(msg)
            self._note(f"no receipt; queued seq={seq} {body.get('type')}")
        return reply

    def _transact(self, obj: dict, expect: str) -> dict:
        if self._sock is None:
            self._online = False
            return {}
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            self._sock.sendall(raw)
        except OSError:
            self._online = False
            return {}
        deadline = time.monotonic() + RECEIPT_WAIT_S
        while time.monotonic() < deadline:
            timeout = max(0.01, deadline - time.monotonic())
            try:
                msg = self._incoming.get(timeout=timeout)
            except queue.Empty:
                continue
            if msg.get("type") == expect and (expect == "HELLO_ACK" or msg.get("seq") == obj.get("seq")):
                if expect == "RECEIPT":
                    self.last_receipt = msg
                self._note(f"{obj.get('type')} seq={obj.get('seq')} -> {msg.get('type')} {msg.get('result', msg.get('accepted'))}")
                return msg
        self._note(f"timeout waiting {expect} for {obj.get('type')} seq={obj.get('seq')}")
        return {}

    def _read_loop(self) -> None:
        buf = b""
        sock = self._sock
        while not self._reader_stop.is_set() and sock is not None:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    self._incoming.put(json.loads(line.decode("utf-8")))
                except ValueError:
                    self._incoming.put({"type": "UNREADABLE", "raw": line.decode("utf-8", "replace")})
        self._online = False

    def _heartbeat_loop(self) -> None:
        while not self._heartbeat_stop.wait(STATUS_PERIOD_S):
            if self._online:
                self.send_status()

    def _resolve_med(self, med: str) -> str:
        if med in _MED_BY_ID:
            return med
        key = med.lower()
        if key in _MED_BY_NAME:
            return MEDS[_MED_BY_NAME[key]]["medId"]
        raise KeyError(med)

    def _note(self, text: str) -> None:
        self.log.append(text)
