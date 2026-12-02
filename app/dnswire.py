"""Minimal DNS wire codec for the single-zone secondary drill.

Only what the drill needs is implemented:
  * building query messages (A / NS / SOA),
  * parsing received messages (questions + answer RRs),
  * building authoritative responses with A / NS / SOA RDATA,
  * SERVFAIL (RCODE=2) responses.

No third-party dependency so the UDP service and the tiny host-side client
(`scripts/dig_lite.py`) share the same codec.
"""
from __future__ import annotations

import os
import socket
import struct
from typing import Any

RCODE_NAMES = {
    0: "NOERROR",
    1: "FORMERR",
    2: "SERVFAIL",
    3: "NXDOMAIN",
    4: "NOTIMP",
    5: "REFUSED",
}

TYPE_NAMES = {
    1: "A",
    2: "NS",
    5: "CNAME",
    6: "SOA",
    12: "PTR",
    28: "AAAA",
}

TYPE_NUMBERS = {name: num for num, name in TYPE_NAMES.items()}
TYPE_NUMBERS.update({"A": 1, "NS": 2, "SOA": 6, "CNAME": 5, "PTR": 12, "AAAA": 28})


def random_id() -> int:
    return int.from_bytes(os.urandom(2), "big")


def encode_name(name: str) -> bytes:
    """Encode a domain name as DNS labels (trailing root zero included)."""
    if name is None:
        return b"\x00"
    text = str(name).strip()
    if text.endswith("."):
        text = text[:-1]
    if text == "":
        return b"\x00"
    out = bytearray()
    for label in text.split("."):
        if not label:
            raise ValueError(f"非法域名: {name!r}")
        raw = label.encode("ascii")
        if len(raw) > 63:
            raise ValueError(f"标签过长: {label!r}")
        out.append(len(raw))
        out += raw
    out.append(0)
    return bytes(out)


def decode_name(msg: bytes, offset: int, depth: int = 0) -> tuple[str, int]:
    """Decode a (possibly compressed) name at `offset`.

    Returns (dotted name without trailing dot, offset just after the name
    in the *current* reading position — for compressed names that is after
    the 2-byte pointer).
    """
    labels: list[str] = []
    next_offset = offset
    jumped = False
    off = offset
    while True:
        if off >= len(msg):
            raise ValueError("DNS 名称越界")
        length = msg[off]
        if length == 0:
            off += 1
            if not jumped:
                next_offset = off
            break
        if length & 0xC0 == 0xC0:
            if off + 1 >= len(msg):
                raise ValueError("压缩指针越界")
            pointer = ((length & 0x3F) << 8) | msg[off + 1]
            if depth > 12:
                raise ValueError("DNS 压缩指针成环")
            if not jumped:
                next_offset = off + 2
            jumped = True
            off = pointer
            continue
        if length > 63:
            raise ValueError("非法标签长度")
        off += 1
        labels.append(msg[off : off + length].decode("ascii", errors="replace"))
        off += length
    return ".".join(labels), next_offset


def build_query(qname: str, qtype: int = 1, qclass: int = 1, tid: int | None = None) -> bytes:
    """Build a standard recursive-ish query with RD=1 and one question."""
    header = struct.pack(
        "!HHHHHH",
        tid if tid is not None else random_id(),
        0x0100,  # RD
        1,       # QDCOUNT
        0, 0, 0,
    )
    return header + encode_name(qname) + struct.pack("!HH", int(qtype), int(qclass))


def _parse_rdata(rtype: int, msg: bytes, rdata_off: int, rdlen: int) -> tuple[str, dict[str, Any] | None]:
    raw = msg[rdata_off : rdata_off + rdlen]
    if rtype == 1 and rdlen == 4:
        return socket.inet_ntoa(raw), None
    if rtype == 2 or rtype == 5 or rtype == 12:
        name, _ = decode_name(msg, rdata_off)
        return name, None
    if rtype == 6 and rdlen >= 20:
        mname, off = decode_name(msg, rdata_off)
        rname, off = decode_name(msg, off)
        serial, refresh, retry, expire, minimum = struct.unpack("!IIIII", msg[off : off + 20])
        soa = {
            "mname": mname,
            "rname": rname,
            "serial": serial,
            "refresh": refresh,
            "retry": retry,
            "expire": expire,
            "minimum": minimum,
        }
        return f"{mname} {rname} {serial}", soa
    return raw.hex(), None


def parse_dns_message(data: bytes) -> dict[str, Any]:
    """Parse a DNS message into header fields, questions and RRs."""
    if len(data) < 12:
        raise ValueError("DNS 报文短于 12 字节")
    tid, flags, qdcount, ancount, nscount, arcount = struct.unpack("!HHHHHH", data[:12])
    rcode = flags & 0x000F

    questions: list[dict[str, Any]] = []
    off = 12
    for _ in range(qdcount):
        name, off = decode_name(data, off)
        qtype, qclass = struct.unpack("!HH", data[off : off + 4])
        off += 4
        questions.append({"name": name, "qtype": qtype, "qclass": qclass})

    records: list[dict[str, Any]] = []
    for section, count in (
        ("answer", ancount),
        ("authority", nscount),
        ("additional", arcount),
    ):
        for _ in range(count):
            name, off = decode_name(data, off)
            rtype, rclass, ttl, rdlen = struct.unpack("!HHIH", data[off : off + 10])
            off += 10
            rdata_off = off
            try:
                data_text, soa = _parse_rdata(rtype, data, rdata_off, rdlen)
            except Exception:
                data_text, soa = data[off : off + rdlen].hex(), None
            records.append(
                {
                    "section": section,
                    "name": name,
                    "type": rtype,
                    "type_name": TYPE_NAMES.get(rtype, str(rtype)),
                    "class": rclass,
                    "ttl": ttl,
                    "rdlen": rdlen,
                    "data": data_text,
                    "soa": soa,
                }
            )
            off += rdlen

    return {
        "id": tid,
        "flags": flags,
        "qr": bool(flags & 0x8000),
        "aa": bool(flags & 0x0400),
        "rd": bool(flags & 0x0100),
        "ra": bool(flags & 0x0080),
        "rcode": rcode,
        "rcode_name": RCODE_NAMES.get(rcode, str(rcode)),
        "questions": questions,
        "answers": [r for r in records if r["section"] == "answer"],
        "authorities": [r for r in records if r["section"] == "authority"],
        "additionals": [r for r in records if r["section"] == "additional"],
        "records": records,
    }


def encode_rdata(rtype: int, value: Any) -> bytes:
    if rtype == 1:  # A
        return socket.inet_aton(str(value))
    if rtype in (2, 5, 12):  # NS / CNAME / PTR
        return encode_name(str(value))
    if rtype == 6:  # SOA
        if not isinstance(value, dict):
            raise ValueError("SOA RDATA 需要字典")
        return (
            encode_name(value["mname"])
            + encode_name(value["rname"])
            + struct.pack(
                "!IIIII",
                int(value["serial"]),
                int(value["refresh"]),
                int(value["retry"]),
                int(value["expire"]),
                int(value["minimum"]),
            )
        )
    raise ValueError(f"演练编解码器不支持的记录类型: {rtype}")


def _encode_name_with_compression(
    name: str, out: bytearray, offset_map: dict[str, int]
) -> None:
    """Append a name, reusing a previously emitted identical full name via a
    compression pointer. Used for referral owner names / NS targets."""
    text = str(name).strip().rstrip(".")
    if text == "":
        out.append(0)
        return
    labels = text.split(".")
    for i, label in enumerate(labels):
        suffix = ".".join(labels[i:])
        if suffix in offset_map:
            pointer = offset_map[suffix] | 0xC000
            out += struct.pack("!H", pointer)
            return
        offset_map[suffix] = len(out)
        raw = label.encode("ascii")
        out.append(len(raw))
        out += raw
    out.append(0)


def build_response(
    query_data: bytes,
    answer_specs: list[dict[str, Any]] | None = None,
    rcode: int = 0,
    aa: bool = True,
    authority_specs: list[dict[str, Any]] | None = None,
    additional_specs: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build a response echoing the first question of `query_data`.

    RR specs: ``{"type": 1|2|6, "ttl": int, "value": ..., "name"?: str}``.
    ``name`` defaults to the question name (emitted as the 0xC00C compression
    pointer, matching the original drill behaviour). Referral NS/glue RRs use
    their own owner names; identical names are emitted via compression
    pointers per RFC 1035 §4.1.4.
    """
    query = parse_dns_message(query_data)
    if not query["questions"]:
        raise ValueError("查询报文没有 question")
    question = query["questions"][0]
    specs = answer_specs or []
    authority_specs = authority_specs or []
    additional_specs = additional_specs or []

    flags = 0x8000  # QR
    if aa:
        flags |= 0x0400  # AA — 辅区对本区是权威；转介报文 AA=0
    if query["flags"] & 0x0100:
        flags |= 0x0100  # RD 回显
    flags |= 0x0080  # RA
    flags |= rcode & 0x000F

    out = bytearray(
        struct.pack(
            "!HHHHHH",
            query["id"],
            flags,
            1,  # QDCOUNT
            len(specs),  # ANCOUNT
            len(authority_specs),  # NSCOUNT
            len(additional_specs),  # ARCOUNT
        )
    )
    # Question section: the question name starts at offset 12.
    question_name = question["name"]
    offset_map = {question_name.rstrip(".").lower(): 12}
    out += encode_name(question_name)
    out += struct.pack("!HH", question["qtype"], question["qclass"])

    for spec in specs:
        rtype = int(spec["type"])
        ttl = int(spec.get("ttl", 0))
        rdata = encode_rdata(rtype, spec["value"])
        out += b"\xc0\x0c"  # NAME -> question name at offset 12
        out += struct.pack("!HHIH", rtype, 1, ttl, len(rdata))
        out += rdata

    # Authority / additional sections (referrals): owner names may differ from
    # the question name and use full name compression.
    for spec in authority_specs + additional_specs:
        rtype = int(spec["type"])
        ttl = int(spec.get("ttl", 0))
        rdata = encode_rdata(rtype, spec["value"])
        owner = spec.get("name") or question_name
        _encode_name_with_compression(owner, out, offset_map)
        out += struct.pack("!HHIH", rtype, 1, ttl, len(rdata))
        out += rdata
    return bytes(out)


def servfail_response(query_data: bytes) -> bytes:
    return build_response(query_data, answer_specs=[], rcode=2, aa=True)
