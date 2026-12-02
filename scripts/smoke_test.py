#!/usr/bin/env python3
"""End-to-end verification for the single-zone secondary DNS drill.

Drives the running Flask app over HTTP and exercises the real UDP DNS service
with raw wire packets (via app.dnswire). Covers the required acceptance path:

  Act A  baseline A answer -> advance past expire -> SERVFAIL
         -> SOA serial equal sync renews -> NOERROR recovery
  Act B  edit primary + publish serial change -> chunked transfer
         -> pause freezes progress -> interrupt discards staging
         -> retry completes -> whole-zone commit serves new IP
  Act C  new serial + immediate interrupt -> advance past expire -> SERVFAIL
         -> retry commits + renews -> recovery with newest data

Environment:
  WEB_BASE   default http://127.0.0.1:8000
  DNS_HOST    default 127.0.0.1
  DNS_PORT    default 5353

Exit code 0 = all checks passed.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.dnswire import build_query, parse_dns_message  # noqa: E402

WEB_BASE = os.environ.get("WEB_BASE", "http://127.0.0.1:8000").rstrip("/")
DNS_HOST = os.environ.get("DNS_HOST", "127.0.0.1")
DNS_PORT = int(os.environ.get("DNS_PORT", "5353"))

failures: list[str] = []
checks = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {label}" + (f"  -- {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(f"{label} {detail}")


def http(method: str, path: str, body: dict | None = None, expect_status: int = 200):
    url = f"{WEB_BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode())
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = json.loads(exc.read().decode() or "{}")
    if status != expect_status:
        raise AssertionError(f"HTTP {method} {path} -> {status}, expected {expect_status}: {payload}")
    return payload


def get_state() -> dict:
    return http("GET", "/api/state")


def wait_state(predicate, timeout: float = 25.0, interval: float = 0.15, label: str = "state"):
    deadline = time.time() + timeout
    last: dict | None = None
    while time.time() < deadline:
        last = get_state()
        try:
            if predicate(last):
                return last
        except Exception:
            pass
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {label}; last transfer={last.get('transfer') if last else None} health={last.get('secondary', {}).get('health') if last else None}")


def dns_query(name: str, qtype: int = 1, timeout: float = 3.0) -> dict:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(build_query(name, qtype), (DNS_HOST, DNS_PORT))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()
    return parse_dns_message(data)


def a_ips(msg: dict) -> list[str]:
    return [a["data"] for a in msg["answers"] if a["type"] == 1]


def add_record(name: str, rtype: str, data: str, ttl: int = 300) -> dict:
    return http("POST", "/api/primary/record",
                {"name": name, "type": rtype, "data": data, "ttl": ttl})


def publish_sync_wait(expect_complete: bool = True, timeout: float = 25.0) -> dict:
    http("POST", "/api/primary/publish", {})
    http("POST", "/api/sync", {})
    statuses = {"complete"} if expect_complete else {"failed", "interrupted"}
    return wait_state(
        lambda x: x["transfer"] is not None and x["transfer"]["status"] in statuses,
        timeout=timeout, label=f"transfer {statuses}",
    )


def wait_transfer_status(statuses, timeout=25.0):
    return wait_state(
        lambda s: s["transfer"] is not None and s["transfer"]["status"] in statuses,
        timeout=timeout, label=f"transfer status in {statuses}",
    )


def main() -> int:
    print(f"== smoke target: web={WEB_BASE} dns={DNS_HOST}:{DNS_PORT} ==")

    # ---------- 0. liveness / page ----------
    health = http("GET", "/healthz")
    check("healthz ok", health.get("ok") is True, str(health))

    with urllib.request.urlopen(f"{WEB_BASE}/", timeout=5) as resp:
        page = resp.read().decode()
    check("index page served", "单区辅 DNS 演练台" in page and "/static/app.js" in page)
    with urllib.request.urlopen(f"{WEB_BASE}/static/app.js", timeout=5) as resp:
        js = resp.read().decode()
    check("static app.js served", "renderState" in js)

    # Deterministic start.
    http("POST", "/api/clock/reset", {})
    s = get_state()
    check("reset serial baseline", s["primary"]["soa"]["serial"] == 2026120101
          and s["secondary"]["committed_serial"] == 2026120101, str(s["secondary"]))
    check("initial health serving", s["secondary"]["health"] == "serving", s["secondary"]["health"])

    # ---------- Act A: baseline -> expiry -> same-serial renewal ----------
    msg = dns_query("www.example.test", 1)
    check("UDP baseline www NOERROR", msg["rcode"] == 0 and msg["rcode_name"] == "NOERROR",
          f"rcode={msg['rcode_name']}")
    check("UDP baseline www -> 10.0.0.11", a_ips(msg) == ["10.0.0.11"], str(a_ips(msg)))
    check("UDP answer has AA", msg["aa"] is True)

    web_q = http("POST", "/api/dns/query", {"name": "www.example.test", "type": "A"})
    check("web API uses real UDP path", web_q["rcode"] == 0 and "10.0.0.11" in a_ips(web_q),
          str(web_q.get("answers")))
    check("web query reports elapsed", isinstance(web_q.get("elapsed_ms"), (int, float)))

    # Also check SOA over UDP.
    soa_msg = dns_query("example.test", 6)
    check("UDP SOA query returns serial", soa_msg["rcode"] == 0
          and soa_msg["answers"] and soa_msg["answers"][0]["soa"]["serial"] == 2026120101,
          str(soa_msg["answers"]))

    http("POST", "/api/clock/advance", {"seconds": 1860})  # 31 min > expire 1800
    s = get_state()
    check("clock advance marks expired", s["secondary"]["health"] == "expired",
          s["secondary"]["health"])
    check("remaining_expire negative", s["secondary"]["remaining_expire"] < 0,
          str(s["secondary"]["remaining_expire"]))

    msg = dns_query("www.example.test", 1)
    check("expired UDP -> SERVFAIL", msg["rcode"] == 2 and msg["rcode_name"] == "SERVFAIL",
          msg["rcode_name"])
    check("SERVFAIL has no answers", msg["answers"] == [])

    web_q = http("POST", "/api/dns/query", {"name": "mail.example.test", "type": "A"})
    check("expired web query -> SERVFAIL", web_q["rcode"] == 2, str(web_q.get("rcode_name")))

    before_expiry_deadline = get_state()["secondary"]["expires_at"]
    sync_resp = http("POST", "/api/sync", {})
    check("same serial sync reports renewed", sync_resp["secondary"]["committed_serial"] == 2026120101)
    s = get_state()
    check("renewal clears expired", s["secondary"]["health"] == "serving", s["secondary"]["health"])
    check("renewal pushes expire deadline forward",
          s["secondary"]["expires_at"] > before_expiry_deadline,
          f"{before_expiry_deadline} -> {s['secondary']['expires_at']}")
    check("last_check same-renewed", s["last_check"] and s["last_check"]["result"] == "same-renewed",
          str(s["last_check"]))

    msg = dns_query("www.example.test", 1)
    check("recovery after renewal -> NOERROR old zone",
          msg["rcode"] == 0 and a_ips(msg) == ["10.0.0.11"], f"{msg['rcode_name']} {a_ips(msg)}")

    # ---------- Act B: serial change -> transfer -> pause/interrupt/retry ----------
    www_id = next(r["id"] for r in get_state()["primary"]["records"] if r["name"] == "www")
    http("POST", "/api/primary/record",
         {"id": www_id, "name": "www", "type": "A", "data": "10.0.0.99", "ttl": 300})
    pub = http("POST", "/api/primary/publish", {})
    check("publish bumps serial", pub["primary"]["soa"]["serial"] == 2026120102,
          str(pub["primary"]["soa"]["serial"]))

    http("POST", "/api/sync", {})
    s = wait_state(lambda x: x["transfer"] is not None and x["transfer"]["status"] == "running",
                   label="transfer running")
    job = s["transfer"]
    check("transfer targets new serial", job["target_serial"] == 2026120102, str(job))
    check("transfer has SOA+RR+SOA chunks", job["total_chunks"] == 7, str(job["total_chunks"]))

    # During transfer the committed zone is still the old one.
    msg = dns_query("www.example.test", 1)
    check("during transfer answers old IP", a_ips(msg) == ["10.0.0.11"], str(a_ips(msg)))

    # Wait until a couple of chunks are in, then pause and verify freeze.
    wait_state(lambda x: x["transfer"]["chunks_done"] >= 2 and x["transfer"]["status"] == "running",
               label="chunks >=2")
    http("POST", "/api/transfer/pause", {})
    s = wait_transfer_status({"paused"})
    time.sleep(0.35)  # let an in-flight chunk settle
    frozen_done = get_state()["transfer"]["chunks_done"]
    check("pause status", get_state()["transfer"]["status"] == "paused")
    time.sleep(1.3)
    s = get_state()
    check("paused progress frozen", s["transfer"]["status"] == "paused"
          and s["transfer"]["chunks_done"] == frozen_done,
          f"frozen={frozen_done} now={s['transfer']['chunks_done']}")
    msg = dns_query("www.example.test", 1)
    check("while paused UDP still serves old zone", a_ips(msg) == ["10.0.0.11"], str(a_ips(msg)))

    # Resume, advance a few chunks, then interrupt.
    http("POST", "/api/transfer/resume", {})
    wait_state(lambda x: x["transfer"]["chunks_done"] >= 3
               and x["transfer"]["status"] == "running", label="resume progress")
    http("POST", "/api/transfer/interrupt", {})
    s = wait_transfer_status({"interrupted"})
    check("interrupt ends job", s["transfer"]["status"] == "interrupted")
    check("interrupt did not commit new serial",
          s["secondary"]["committed_serial"] == 2026120101,
          str(s["secondary"]["committed_serial"]))
    check("interrupt left partial progress < total",
          s["transfer"]["chunks_done"] < s["transfer"]["total_chunks"], str(s["transfer"]))
    msg = dns_query("www.example.test", 1)
    check("after interrupt UDP still old complete zone", a_ips(msg) == ["10.0.0.11"], str(a_ips(msg)))

    # Retry -> full transfer -> atomic commit.
    http("POST", "/api/transfer/retry", {})
    s = wait_state(lambda x: x["transfer"] is not None and x["transfer"]["status"] == "complete",
                   timeout=25, label="retry complete")
    check("retry transfer complete", s["transfer"]["status"] == "complete"
          and s["transfer"]["chunks_done"] == s["transfer"]["total_chunks"])
    check("commit replaced whole zone serial",
          s["secondary"]["committed_serial"] == 2026120102,
          str(s["secondary"]["committed_serial"]))
    check("commit adopted new www IP in snapshot",
          any(r["name"] == "www" and r["data"] == "10.0.0.99"
              for r in s["secondary"]["committed_records"]))
    check("commit renewed deadlines", s["secondary"]["health"] == "serving")
    msg = dns_query("www.example.test", 1)
    check("after commit UDP serves new IP 10.0.0.99", a_ips(msg) == ["10.0.0.99"], str(a_ips(msg)))
    web_q = http("POST", "/api/dns/query", {"name": "www.example.test", "type": "A"})
    check("web query sees new IP", a_ips(web_q) == ["10.0.0.99"], str(a_ips(web_q)))

    # Same serial now -> renewal path still works after a transfer.
    http("POST", "/api/sync", {})
    s = get_state()
    check("post-transfer same serial renews", s["last_check"]["result"] == "same-renewed"
          and s["secondary"]["committed_serial"] == 2026120102)

    # ---------- Act C: interrupted transfer + expiry -> retry recovery ----------
    www_id = next(r["id"] for r in get_state()["primary"]["records"] if r["name"] == "www")
    http("POST", "/api/primary/record",
         {"id": www_id, "name": "www", "type": "A", "data": "10.0.0.100", "ttl": 300})
    http("POST", "/api/primary/publish", {})  # serial 2026120103
    http("POST", "/api/sync", {})
    wait_transfer_status({"running"})
    time.sleep(0.25)
    http("POST", "/api/transfer/interrupt", {})
    wait_transfer_status({"interrupted"})
    check("Act C interrupted with serial .103 pending",
          get_state()["transfer"]["target_serial"] == 2026120103)
    msg = dns_query("www.example.test", 1)
    check("Act C before expiry still serves .99", a_ips(msg) == ["10.0.0.99"], str(a_ips(msg)))

    # Push past the expire deadline inherited from the .102 commit (A0+3660).
    http("POST", "/api/clock/advance", {"seconds": 2000})
    s = get_state()
    check("Act C clock expired again", s["secondary"]["health"] == "expired",
          s["secondary"]["health"])
    msg = dns_query("www.example.test", 1)
    check("Act C expired (transfer unfinished) -> SERVFAIL", msg["rcode"] == 2, msg["rcode_name"])

    http("POST", "/api/transfer/retry", {})
    s = wait_state(lambda x: x["transfer"] and x["transfer"]["status"] == "complete",
                   timeout=25, label="Act C retry complete")
    check("Act C retry committed .103", s["secondary"]["committed_serial"] == 2026120103,
          str(s["secondary"]["committed_serial"]))
    check("Act C recovery health serving", s["secondary"]["health"] == "serving",
          s["secondary"]["health"])
    msg = dns_query("www.example.test", 1)
    check("Act C recovered -> newest IP 10.0.0.100",
          msg["rcode"] == 0 and a_ips(msg) == ["10.0.0.100"],
          f"{msg['rcode_name']} {a_ips(msg)}")

    # ---------- Act D: delegation glue gate rejects then accepts the switch ----------
    serial_before_d = get_state()["secondary"]["committed_serial"]
    deadline_before_d = get_state()["secondary"]["expires_at"]
    add_record("lab", "NS", "ns1.lab.example.test.", 3600)  # in-subtree NS, no glue yet
    s = publish_sync_wait(expect_complete=False)
    check("D1 glue-missing transfer failed", s["transfer"]["status"] == "failed", str(s["transfer"]))
    check("D1 failure reports missing glue", "缺胶水" in (s["transfer"].get("error") or ""),
          str(s["transfer"].get("error")))
    check("D1 switch refused: old serial kept",
          s["secondary"]["committed_serial"] == serial_before_d,
          str(s["secondary"]["committed_serial"]))
    check("D1 switch refused: old expire deadline kept",
          s["secondary"]["expires_at"] == deadline_before_d,
          f"{deadline_before_d} -> {s['secondary']['expires_at']}")
    # Old zone still answers while the bad new zone is refused.
    msg = dns_query("www.example.test", 1)
    check("D1 old zone still answers after refusal", a_ips(msg) == ["10.0.0.100"], str(a_ips(msg)))
    # No referral visible yet: the delegation was never committed.
    msg = dns_query("lab.example.test", 2)
    check("D1 uncommitted delegation gives no referral",
          msg["rcode"] == 3 and msg["authorities"] == [], msg["rcode_name"])

    # Retry without fixing glue -> rejected again.
    http("POST", "/api/transfer/retry", {})
    s = wait_state(lambda x: x["transfer"] is not None and x["transfer"]["status"] == "failed",
                   timeout=20, label="retry failed again")
    check("D2 retry without glue rejected again",
          s["transfer"]["status"] == "failed" and "缺胶水" in (s["transfer"]["error"] or ""),
          str(s["transfer"]))
    check("D2 serial still unchanged", s["secondary"]["committed_serial"] == serial_before_d)

    # Add the missing glue, publish, retry -> accepted, whole zone replaced.
    add_record("ns1.lab", "A", "10.0.1.53", 600)
    s = publish_sync_wait(expect_complete=True)
    check("D3 glue added -> transfer complete", s["transfer"]["status"] == "complete",
          str(s["transfer"]))
    check("D3 new serial committed", s["secondary"]["committed_serial"] > serial_before_d,
          str(s["secondary"]["committed_serial"]))

    # ---------- Act E: real UDP referrals over the wire ----------
    delegs = get_state()["secondary"]["delegations"]
    lab = next((d for d in delegs if d["owner"] == "lab.example.test"), None)
    check("E0 snapshot lists lab delegation glue_ok", lab is not None and lab["glue_ok"] is True,
          str(delegs))

    # E1: A query at the delegation point -> NOERROR AA=0, empty answer, NS + glue.
    msg = dns_query("lab.example.test", 1)
    check("E1 referral NOERROR AA=0 empty answer",
          msg["rcode"] == 0 and msg["aa"] is False and msg["answers"] == [],
          f"rcode={msg['rcode_name']} aa={msg['aa']} an={len(msg['answers'])}")
    check("E1 authority lists delegation NS",
          [a["data"] for a in msg["authorities"] if a["type"] == 2]
          == ["ns1.lab.example.test"], str(msg["authorities"]))
    check("E1 additional lists in-subtree A glue",
          [(a["name"], a["data"]) for a in msg["additionals"] if a["type"] == 1]
          == [("ns1.lab.example.test", "10.0.1.53")], str(msg["additionals"]))
    check("E1 glue/NS share the committed zone TTLs",
          next(a for a in msg["authorities"] if a["type"] == 2)["ttl"] == 3600
          and next(a for a in msg["additionals"] if a["type"] == 1)["ttl"] == 600)

    # E2: query beneath the delegation -> same referral.
    msg = dns_query("host.lab.example.test", 1)
    check("E2 sub-name A gets same referral",
          msg["rcode"] == 0 and msg["aa"] is False and msg["answers"] == []
          and [a["data"] for a in msg["authorities"] if a["type"] == 2]
          == ["ns1.lab.example.test"]
          and [a["data"] for a in msg["additionals"] if a["type"] == 1] == ["10.0.1.53"],
          msg["rcode_name"])

    # E3: NS and SOA queries at/under the delegation point also refer.
    for qtype, qname in ((2, "lab.example.test"), (6, "host.lab.example.test")):
        msg = dns_query(qname, qtype)
        check(f"E3 {qname} type={qtype} referral",
              msg["rcode"] == 0 and msg["aa"] is False and msg["answers"] == []
              and any(a["type"] == 2 for a in msg["authorities"]),
              msg["rcode_name"])

    # E4: parent A record at the delegation name must NOT shadow the referral.
    add_record("lab", "A", "10.0.1.99", 300)
    s = publish_sync_wait(expect_complete=True)
    check("E4 parent A + delegation committed", s["transfer"]["status"] == "complete")
    msg = dns_query("lab.example.test", 1)
    check("E4 referral beats parent A record",
          msg["aa"] is False and msg["answers"] == []
          and any(a["type"] == 2 for a in msg["authorities"]),
          f"answers={msg['answers']}")

    # E5: nested delegation -> first one from the apex wins.
    add_record("deep.lab", "NS", "nsx.deep.lab.example.test.", 3600)
    add_record("nsx.deep.lab", "A", "10.0.2.54", 300)
    s = publish_sync_wait(expect_complete=True)
    check("E5 nested delegation committed", s["transfer"]["status"] == "complete")
    msg = dns_query("host.deep.lab.example.test", 1)
    check("E5 closest-to-apex delegation lab wins",
          msg["aa"] is False
          and [a["name"] for a in msg["authorities"] if a["type"] == 2]
          == ["lab.example.test"]
          and [a["data"] for a in msg["additionals"] if a["type"] == 1] == ["10.0.1.53"],
          str(msg["authorities"]))

    # E6: external NS target needs no glue: empty additional is acceptable.
    add_record("ext", "NS", "ns.other.example.", 3600)
    s = publish_sync_wait(expect_complete=True)
    check("E6 external-NS delegation accepted without glue",
          s["transfer"]["status"] == "complete", str(s["transfer"]))
    msg = dns_query("ext.example.test", 1)
    check("E6 external referral NOERROR AA=0 no glue",
          msg["rcode"] == 0 and msg["aa"] is False and msg["answers"] == []
          and [a["data"] for a in msg["authorities"] if a["type"] == 2]
          == ["ns.other.example"] and msg["additionals"] == [],
          str(msg))

    # E7: the web query API returns the real UDP referral sections too.
    web_q = http("POST", "/api/dns/query", {"name": "host.lab.example.test", "type": "A"})
    check("E7 web API exposes referral sections",
          web_q["rcode"] == 0 and web_q["aa"] is False and web_q["answers"] == []
          and any(a["type"] == 2 for a in web_q["authorities"])
          and any(a["type"] == 1 for a in web_q["additionals"]),
          str(web_q))

    # E8: after expiry, even delegation names return SERVFAIL (no stale referrals).
    http("POST", "/api/clock/advance", {"seconds": 100000})
    s = get_state()
    check("E8 expired health", s["secondary"]["health"] == "expired")
    msg = dns_query("lab.example.test", 1)
    check("E8 expired delegation query -> SERVFAIL", msg["rcode"] == 2 and msg["answers"] == []
          and msg["authorities"] == [], msg["rcode_name"])

    # ---------- log sanity ----------
    logs = get_state()["log"]
    joined = "\n".join(e["msg"] for e in logs)
    for needle in ["核对 SOA", "整区替换", "中断", "续期", "SERVFAIL"]:
        check(f"event log contains {needle!r}", needle in joined)

    http("POST", "/api/clock/reset", {})  # leave a clean drill state
    print(f"\n== {checks - len(failures)}/{checks} checks passed ==")
    if failures:
        print("FAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("ALL SMOKE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
