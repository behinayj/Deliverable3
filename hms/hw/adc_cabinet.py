"""Part A ADC interactive cabinet (one unit: ADC-01).

Session, roles, drawers, modes, lockout, audit, and HMS JSON-lines via AdcSimulator.
Does not copy Part A C++ modules.
"""
from __future__ import annotations

from datetime import timedelta

from hms.hw.adc_simulator import SimFault

ADC_ID = "ADC-01"
IDLE_S = 45
DRAWER_AJAR_S = 30
LOCKOUT_S = 5 * 60
LOCAL_LOW = 10

USERS = {
    "nurse1": {"password": "nurse1", "role": "Nurse", "name": "Nurse"},
    "pharm1": {"password": "pharm1", "role": "Pharmacist", "name": "Pharmacist"},
    "tech1": {"password": "tech1", "role": "Technician", "name": "Technician"},
    "admin1": {"password": "admin1", "role": "Supervisor", "name": "Supervisor"},
    "it1": {"password": "it1", "role": "Technician", "name": "IT"},
}

MEDS = [
    {"drawer": 1, "medId": "MED-MORPH-10", "name": "Morphine 10mg", "stock": 15},
    {"drawer": 2, "medId": "MED-HYDRO-2", "name": "Hydromorphone 2mg", "stock": 8},
    {"drawer": 3, "medId": "MED-ACET-500", "name": "Acetaminophen 500mg", "stock": 50},
    {"drawer": 4, "medId": "MED-INS-100", "name": "Insulin 100u/ml", "stock": 12},
]

DISPENSE_ROLES = {"Nurse", "Supervisor"}
RESTOCK_ROLES = {"Pharmacist", "Technician", "Supervisor"}
MAINT_ROLES = {"Pharmacist", "Technician", "Supervisor"}
CLEAR_ROLES = {"Technician", "Supervisor"}
SUPER_ROLES = {"Supervisor"}

SCREENS = (
    "main", "login", "dispense", "restock", "inventory", "mode", "fault",
    "clear_fault", "hms", "safety", "audit", "unlock", "exit",
)


class AdcCabinet:
    def __init__(self, sim, clock, adc_id: str = ADC_ID):
        self._sim, self._clock, self.adc_id = sim, clock, adc_id
        self.user = None
        self.role = None
        self.mode = "Dispensing"
        self.fault = False
        self.actuators = True
        self.drawer_locked = True
        self.drawer_open = False
        self.drawer_opened_at = None
        self.open_drawer = None
        self.jammed = set()
        self.discrepancy = set()
        self.fails = 0
        self.lockout_until = None
        self.last_activity = clock.now()
        self.flash = None  # (level, text)
        self.audit: list[dict] = []
        self.inventory = {m["medId"]: m["stock"] for m in MEDS}
        self._low_alarm = False
        self._ajar_sent = False
        self._auth_alarm = False
        self._note("system", "ADC-01 ready")

    def snapshot(self) -> dict:
        now = self._clock.now()
        hms = "DISCONNECTED" if (self._sim is None or self._sim.is_lost(self.adc_id) or self.mode == "Offline") else "CONNECTED"
        pending = self._sim.pending_count(self.adc_id) if self._sim else 0
        rows = []
        for m in MEDS:
            qty = self.inventory[m["medId"]]
            rows.append({**m, "qty": qty, "low": qty < LOCAL_LOW, "jammed": m["drawer"] in self.jammed})
        return {
            "adc_id": self.adc_id, "user": self.user, "role": self.role, "mode": self.mode,
            "fault": self.fault, "actuators": self.actuators, "hms": hms, "pending": pending,
            "locked": self._locked(now), "drawer_open": self.drawer_open, "open_drawer": self.open_drawer,
            "jammed": sorted(self.jammed), "discrepancy": sorted(self.discrepancy),
            "inventory": rows, "meds": MEDS, "users": list(USERS), "audit": list(reversed(self.audit[-50:])),
            "flash": self.flash, "receipts": self._sim.recent_receipts(self.adc_id) if self._sim else [],
        }

    def handle(self, action: str, params: dict) -> str:
        """Run an action. Returns the screen to show next."""
        now = self._clock.now()
        self._timeouts(now)
        if action not in ("idle_logout", "idle_check"):
            self.last_activity = now
        if action == "screen":
            s = params.get("screen", "main")
            return s if s in SCREENS else "main"
        self.flash = None
        fn = getattr(self, f"do_{action}", None)
        if fn is None:
            self.flash = ("error", "Unknown action")
            return "main"
        return fn(params, now)

    def _timeouts(self, now) -> None:
        if self.user and self.last_activity and now - self.last_activity >= timedelta(seconds=IDLE_S):
            who = self.user
            self._logout()
            self._hms_event("SESSION_TIMEOUT", {"timeoutS": IDLE_S, "user": who})
            self.flash = ("warning", "Logged out after 45 s inactivity")
        if self.drawer_open and self.drawer_opened_at and not self._ajar_sent:
            if now - self.drawer_opened_at >= timedelta(seconds=DRAWER_AJAR_S):
                self._hms_alarm("DOOR_AJAR")
                self._ajar_sent = True
                self._note(self.user or "system", "Drawer-open alert (30 s)")
                self.flash = ("warning", "Drawer open > 30 s — DOOR_AJAR sent to HMS")

    def _locked(self, now) -> bool:
        return self.lockout_until is not None and now < self.lockout_until

    def _need(self, roles=None, login=True) -> bool:
        if login and not self.user:
            self.flash = ("error", "Log in first")
            return False
        if roles and self.role not in roles:
            self.flash = ("error", f"Role {self.role or '(none)'} is not allowed")
            return False
        return True

    def do_home(self, params, now):
        return "main"

    def do_idle_check(self, params, now):
        return "main"

    def do_screen(self, params, now):
        s = params.get("screen", "main")
        return s if s in SCREENS else "main"

    def do_login(self, params, now):
        if self._locked(now):
            self.flash = ("error", "Account lockout (5 min after 3 failed logins)")
            return "login"
        u, p = (params.get("username") or "").strip(), params.get("password") or ""
        rec = USERS.get(u)
        if rec and rec["password"] == p:
            self.user, self.role, self.fails = u, rec["role"], 0
            self.lockout_until = None
            self._note(u, f"Login {rec['role']}")
            self._hms_event("LOGIN", {"user": u, "role": rec["role"]})
            if self._auth_alarm:
                self._hms_clear("UNAUTHORIZED_ACCESS")
                self._auth_alarm = False
            self._push_status()
            self.flash = ("ok", f"Logged in as {u} ({rec['role']})")
            return "main"
        self.fails += 1
        self._note(u or "unknown", "Failed login")
        if self.fails >= 3:
            self.lockout_until = now + timedelta(seconds=LOCKOUT_S)
            self._hms_event("UNAUTHORIZED", {"reason": "3 failed logins"})
            self._hms_alarm("UNAUTHORIZED_ACCESS")
            self._auth_alarm = True
            self.flash = ("error", "3 failed logins — locked 5 minutes")
        else:
            self.flash = ("error", f"Bad credentials ({self.fails}/3)")
        return "login"

    def do_logout(self, params, now):
        if self.user:
            self._note(self.user, "Logout")
            self._hms_event("LOGIN", {"user": self.user, "action": "logout"})
        self._logout()
        self.flash = ("ok", "Logged out")
        return "main"

    def do_dispense(self, params, now):
        if not self._need(DISPENSE_ROLES):
            return "dispense"
        if self.mode in ("Maintenance", "Offline") or self.fault:
            self.flash = ("error", "Cannot dispense in Maintenance, Offline, or Fault")
            return "dispense"
        med = params.get("medId")
        try:
            qty = int(params.get("qty", "0"))
        except ValueError:
            qty = 0
        patient = (params.get("patient") or "").strip()
        if med not in self.inventory or qty < 1 or not patient:
            self.flash = ("error", "Medication, quantity ≥ 1, and patient ID are required")
            return "dispense"
        drawer = next(m["drawer"] for m in MEDS if m["medId"] == med)
        if drawer in self.jammed:
            self.fault = True
            self.actuators = False
            self.mode = "Dispensing"
            self._note(self.user, f"Dispense from jammed drawer {drawer} → Fault")
            self._hms_alarm("HARDWARE_FAULT")
            self._hms_alarm("DISPENSE_FAILURE")
            self._push_status(health="FAULT", faults=["JAM", f"DRAWER_{drawer}"])
            self.flash = ("error", f"Drawer {drawer} jammed — system Fault, actuators off")
            return "dispense"
        if self.inventory[med] < qty:
            self.flash = ("error", "Insufficient stock")
            return "dispense"
        self.inventory[med] -= qty
        self.drawer_locked = False
        self._open_drawer(drawer, now)
        name = next(m["name"] for m in MEDS if m["medId"] == med)
        self._note(self.user, f"Dispense {qty} {name} patient {patient}; drawer {drawer} unlocked")
        self._hms_event("DISPENSE", {"medId": med, "qty": qty, "patient": patient, "remaining": self.inventory[med], "user": self.user})
        self._hms_event("DRAWER_OPEN", {"drawer": drawer})
        self._maybe_low(med)
        self._push_status(door="OPEN")
        self.flash = ("ok", f"Dispensed {qty} × {name}; drawer {drawer} unlocked")
        return "dispense"

    def do_restock(self, params, now):
        if not self._need(RESTOCK_ROLES):
            return "restock"
        med = params.get("medId")
        try:
            qty = int(params.get("qty", "0"))
        except ValueError:
            qty = 0
        if med not in self.inventory or qty < 1:
            self.flash = ("error", "Medication and quantity ≥ 1 required")
            return "restock"
        self.inventory[med] += qty
        name = next(m["name"] for m in MEDS if m["medId"] == med)
        self._note(self.user, f"Restock {qty} {name} → {self.inventory[med]}")
        self._hms_event("INVENTORY_UPDATE", {"medId": med, "qty": self.inventory[med], "added": qty, "user": self.user})
        self._push_status()
        self.flash = ("ok", f"Restocked {name}; stock {self.inventory[med]}")
        return "restock"

    def do_mode(self, params, now):
        if not self._need():
            return "mode"
        mode = params.get("mode")
        if mode not in ("Dispensing", "Maintenance", "Offline"):
            self.flash = ("error", "Unknown mode")
            return "mode"
        if mode == "Maintenance" and self.role not in MAINT_ROLES:
            self.flash = ("error", "Maintenance needs Pharmacist, Technician, or Supervisor")
            return "mode"
        if self.fault and mode == "Dispensing":
            self.flash = ("error", "Clear the system fault first")
            return "mode"
        prev = self.mode
        self.mode = mode
        self._note(self.user, f"Mode {prev} → {mode}")
        self._hms_event("MODE_SWITCH", {"mode": mode, "from": prev})
        if mode == "Offline":
            self._disconnect()
            self.flash = ("warning", "Mode Offline — HMS disconnected, events queued")
        else:
            if prev == "Offline":
                self._reconnect()
            health = "WARNING" if mode == "Maintenance" else ("FAULT" if self.fault else "OK")
            self._push_status(health=health)
            self.flash = ("ok", f"Mode is {mode}")
        return "mode"

    def do_fault_inject(self, params, now):
        if not self._need():
            return "fault"
        try:
            d = int(params.get("drawer", "0"))
        except ValueError:
            d = 0
        kind = params.get("kind", "jam")
        if d < 1 or d > 10:
            self.flash = ("error", "Drawer must be 1–10")
            return "fault"
        bucket = self.jammed if kind == "jam" else self.discrepancy
        bucket.add(d)
        self._hms_alarm("HARDWARE_FAULT")
        self._note(self.user, f"Inject {kind} drawer {d}")
        self.flash = ("warning", f"Drawer {d} {kind} injected — HARDWARE_FAULT on HMS")
        return "fault"

    def do_fault_remove(self, params, now):
        if not self._need():
            return "fault"
        try:
            d = int(params.get("drawer", "0"))
        except ValueError:
            d = 0
        kind = params.get("kind", "jam")
        bucket = self.jammed if kind == "jam" else self.discrepancy
        bucket.discard(d)
        self._note(self.user, f"Remove {kind} drawer {d}")
        if not self.jammed and not self.discrepancy and not self.fault:
            self._hms_clear("HARDWARE_FAULT")
            self._push_status(health="OK", faults=[])
            self.flash = ("ok", f"Drawer {d} {kind} removed; HARDWARE_FAULT cleared")
        else:
            self.flash = ("ok", f"Drawer {d} {kind} removed (sensor clear)")
        return "fault"

    def do_clear_fault(self, params, now):
        if not self._need(CLEAR_ROLES):
            return "clear_fault"
        if self.jammed or self.discrepancy:
            self.flash = ("error", "Sensors not clear — remove jam/discrepancy first")
            return "clear_fault"
        self.fault = False
        self.actuators = True
        self._hms_clear("HARDWARE_FAULT")
        self._hms_clear("DISPENSE_FAILURE")
        self._push_status(health="OK", faults=[])
        self._note(self.user, "System fault cleared; actuators restored")
        self.flash = ("ok", "Fault cleared, actuators on")
        return "clear_fault"

    def do_hms_disconnect(self, params, now):
        self._disconnect()
        self._note(self.user or "system", "HMS disconnect")
        self.flash = ("warning", "HMS disconnected — messages queued")
        return "hms"

    def do_hms_reconnect(self, params, now):
        n = self._sim.pending_count(self.adc_id) if self._sim else 0
        self._reconnect()
        if self.mode == "Offline":
            self.mode = "Dispensing"
            self._hms_event("MODE_SWITCH", {"mode": "Dispensing", "from": "Offline"})
        self._push_status()
        self._note(self.user or "system", f"HMS reconnect; flushed {n}")
        self.flash = ("ok", f"Reconnected; flushed {n} queued message(s) replayed=true")
        return "hms"

    def do_unlock(self, params, now):
        u, p = (params.get("username") or "").strip(), params.get("password") or ""
        rec = USERS.get(u)
        if not rec or rec["role"] not in SUPER_ROLES or rec["password"] != p:
            self.flash = ("error", "Supervisor credentials required")
            return "unlock"
        self.lockout_until = None
        self.fails = 0
        self._close_drawer(now, send_clear=True)
        if self._auth_alarm:
            self._hms_clear("UNAUTHORIZED_ACCESS")
            self._auth_alarm = False
        self._note(u, "Admin unlock (lockout + drawers)")
        self._hms_event("LOGIN", {"user": u, "action": "admin_unlock"})
        self.flash = ("ok", "Unlocked by supervisor")
        return "unlock"

    def do_idle_logout(self, params, now):
        self.last_activity = now - timedelta(seconds=IDLE_S + 1)
        self._timeouts(now)
        return "main"

    def do_close_drawer(self, params, now):
        if not self.drawer_open:
            self.flash = ("ok", "Drawer already closed")
            return params.get("next") or "safety"
        self._close_drawer(now, send_clear=True)
        self.flash = ("ok", "Drawer closed — DOOR_AJAR cleared on HMS")
        return params.get("next") or "safety"

    def do_force_ajar(self, params, now):
        if not self.drawer_open:
            self.flash = ("error", "Drawer is closed — open it with Dispense first, or this alert will not fire")
            return "safety"
        self.drawer_opened_at = now - timedelta(seconds=DRAWER_AJAR_S)
        self._ajar_sent = False
        self._timeouts(now)
        return "safety"

    def do_exit(self, params, now):
        if self.user:
            self.do_logout(params, now)
        self.flash = ("ok", "ADC session ended")
        return "exit"

    def _open_drawer(self, drawer, now):
        self.drawer_open = True
        self.open_drawer = drawer
        self.drawer_opened_at = now
        self.drawer_locked = False
        self._ajar_sent = False

    def _close_drawer(self, now, send_clear=True):
        was_open = self.drawer_open
        self.drawer_open = False
        self.drawer_opened_at = None
        self.open_drawer = None
        self.drawer_locked = True
        if send_clear and (was_open or self._ajar_sent):
            self._hms_clear("DOOR_AJAR")
        self._ajar_sent = False
        self._push_status(door="CLOSED")

    def _logout(self):
        self.user = None
        self.role = None

    def _disconnect(self):
        if self._sim:
            self._sim.inject(self.adc_id, SimFault.LINK_LOSS)

    def _reconnect(self):
        if self._sim:
            self._sim.inject(self.adc_id, SimFault.RESTORE)

    def _push_status(self, health=None, door=None, faults=None):
        if health is None:
            health = "FAULT" if self.fault else ("WARNING" if self.mode == "Maintenance" else "OK")
        if door is None:
            door = "OPEN" if self.drawer_open else "CLOSED"
        if faults is None:
            faults = [f"JAM_{d}" for d in sorted(self.jammed)] + [f"DISC_{d}" for d in sorted(self.discrepancy)]
            if self.fault and not faults:
                faults = ["FAULT"]
        if self._sim:
            self._sim.apply_cabinet(self.adc_id, dict(self.inventory), health, door, faults, status=True)
        low = any(q < LOCAL_LOW for q in self.inventory.values())
        if low and not self._low_alarm:
            self._hms_alarm("LOW_STOCK")
            self._low_alarm = True
        elif not low and self._low_alarm:
            self._hms_clear("LOW_STOCK")
            self._low_alarm = False

    def _maybe_low(self, med):
        if self.inventory[med] < LOCAL_LOW:
            self._note(self.user, f"Low stock {med}={self.inventory[med]}")

    def _hms_event(self, etype, details):
        if self._sim:
            self._sim.send_event(self.adc_id, etype, details)

    def _hms_alarm(self, atype):
        if self._sim:
            self._sim.raise_named(self.adc_id, atype)

    def _hms_clear(self, atype):
        if self._sim:
            self._sim.clear_named(self.adc_id, atype)

    def _note(self, user, text):
        t = self._clock.now()
        self.audit.append({"t": t.isoformat() if t else "", "user": user or "", "text": text})
