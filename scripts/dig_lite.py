#!/usr/bin/env python3
"""Tiny stdlib-only DNS client for the drill's local UDP service.

Usage:
    python3 scripts/dig_lite.py [host] [port] [name] [type]

Defaults: 127.0.0.1 5353 www.example.test A

Examples:
    python3 scripts/dig_lite.py
    python3 scripts/dig_lite.py 127.0.0.1 5353 example.test SOA
    python3 scripts/dig_lite.py localhost 5353 www.example.test A
"""
from __future__ import annotations

import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.dnswire import TYPE_NAMES, build_query, parse_dns_message  # noqa: E402


def main() -> int:
    host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 5353
    name = sys.argv[3] if len(sys.argv) > 3 else "www.example.test"
    qtype_text = sys.argv[4].upper() if len(sys.argv) > 4 else "A"
    qtype = {"A": 1, "NS": 2, "SOA": 6, "CNAME": 5, "AAAA": 28}.get(qtype_text, 1)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(3.0)
    try:
        sock.sendto(build_query(name, qtype), (host, port))
        data, _ = sock.recvfrom(4096)
    except OSError as exc:
        print(f";; query failed: {exc}", file=sys.stderr)
        return 2
    finally:
        sock.close()

    msg = parse_dns_message(data)
    print(f"; <<>> drill-dig {host} {port} {name} {qtype_text}")
    print(
        f";; ->>HEADER<<- id={msg['id']} flags=0x{msg['flags']:04x} "
        f"rcode={msg['rcode_name']} aa={msg['aa']} rd={msg['rd']}"
    )
    print(f"; flags: QR=1 AA={1 if msg['aa'] else 0} "
          f"ANCOUNT={len(msg['answers'])} NSCOUNT={len(msg['authorities'])} "
          f"ARCOUNT={len(msg['additionals'])}")
    for q in msg["questions"]:
        print(f"; QUESTION SECTION: {q['name']} {TYPE_NAMES.get(q['qtype'], q['qtype'])}")
    if msg["answers"]:
        print(";; ANSWER SECTION:")
        for ans in msg["answers"]:
            print(
                f"{ans['name']:<30} {ans['ttl']:>6} IN {ans['type_name']:<5} {ans['data']}"
            )
    if msg["authorities"]:
        print(";; AUTHORITY SECTION:")
        for ans in msg["authorities"]:
            print(
                f"{ans['name']:<30} {ans['ttl']:>6} IN {ans['type_name']:<5} {ans['data']}"
            )
    if msg["additionals"]:
        print(";; ADDITIONAL SECTION:")
        for ans in msg["additionals"]:
            print(
                f"{ans['name']:<30} {ans['ttl']:>6} IN {ans['type_name']:<5} {ans['data']}"
            )
    if not (msg["answers"] or msg["authorities"] or msg["additionals"]):
        print("; (no answer records)")
    return 0 if msg["rcode"] in (0, 3) else 1


if __name__ == "__main__":
    raise SystemExit(main())
