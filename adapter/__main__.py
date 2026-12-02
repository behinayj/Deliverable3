"""Run the guest adapter against a live HMS (default TCP 5050).

  python -m adapter
  python -m adapter --host 127.0.0.1 --port 5050
  python -m adapter --once          # HELLO + one STATUS, print replies, exit
"""
from __future__ import annotations

import argparse
import sys

from adapter.guest import ADC_ID, GuestAdapter


def main() -> int:
    ap = argparse.ArgumentParser(description="Part A guest adapter for HMS JSON-lines TCP")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5050)
    ap.add_argument("--adc-id", default=ADC_ID)
    ap.add_argument("--once", action="store_true", help="HELLO + one STATUS then exit (format freeze)")
    args = ap.parse_args()
    g = GuestAdapter(args.host, args.port, args.adc_id)
    try:
        ack = g.connect(heartbeat=not args.once)
    except OSError as e:
        print(f"connect failed: {e}", file=sys.stderr)
        return 1
    print("HELLO_ACK", ack)
    if not ack.get("accepted"):
        g.close()
        return 2
    if args.once:
        rec = g.send_status()
        print("STATUS RECEIPT", rec)
        g.close()
        return 0 if rec.get("result") == "ACCEPTED" else 3
    print("heartbeat STATUS every 5 s. Commands: status, dispense [med] [qty], ajar, jam,")
    print("unauthorized, login, offline, restore, quit")
    print("Type commands at the ADC> prompt (PowerShell: stay in this window).")
    try:
        while True:
            sys.stdout.flush()
            try:
                line = input("ADC> ")
            except EOFError:
                break
            cmd = line.strip()
            if not cmd:
                continue
            parts = cmd.split()
            op = parts[0].lower()
            if op in ("quit", "exit"):
                break
            if op == "status":
                print(g.send_status())
            elif op == "dispense":
                med = parts[1] if len(parts) > 1 else "MED-ACET-500"
                qty = int(parts[2]) if len(parts) > 2 else 1
                print(g.dispense(med, qty))
            elif op == "ajar":
                print(g.drawer_open())
                print(g.drawer_ajar())
            elif op == "jam":
                print(g.jam())
            elif op == "unauthorized":
                print(g.unauthorized())
            elif op == "login":
                print(g.login())
            elif op == "offline":
                g.go_offline()
                print("offline")
            elif op == "restore":
                print("flushed", g.restore(heartbeat=True))
            else:
                print("unknown command", op)
    except KeyboardInterrupt:
        pass
    g.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
