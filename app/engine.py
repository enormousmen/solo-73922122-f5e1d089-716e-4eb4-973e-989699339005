"""Drill engine for the single-zone secondary DNS exercise.

Models the exact behaviour requested:

* The simulated *primary* zone is editable (SOA timers/serial, A/NS records).
* A virtual clock drives SOA refresh/expire deadlines — real wall time only
  paces the simulated zone transfer chunks.
* ``sync()`` performs the SOA serial check:
    - primary serial == committed secondary serial  -> just renew timers;
    - primary serial  > committed secondary serial  -> start a chunked AXFR-like
      transfer; the staged zone is only atomically committed when every chunk
      has arrived (whole-zone replacement + renewal);
    - transfer can be paused / interrupted; an interrupted transfer discards
      staged data and can be retried.
* The UDP answer path always uses the last *complete* committed zone while a
  transfer is in flight; once ``virtual_now >= expire deadline`` it returns
  SERVFAIL.
"""
from __future__ import annotations

import copy
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from ipaddress import IPv4Address
from typing import Any

ZONE = "example.test"

# Drill clock starts at 2026-12-01 09:00:00 UTC (the day of the exercise).
ANCHOR_TS = int(datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc).timestamp())
MAX_CLOCK_STEP = 3650 * 86400  # custom advance cap: ~10 years

DEFAULT_SOA: dict[str, Any] = {
    "mname": "ns1.example.test.",
    "rname": "admin.example.test.",
    "serial": 2026120101,
    "refresh": 600,   # 10 分钟
    "retry": 120,     # 2 分钟
    "expire": 1800,   # 30 分钟 —— 便于演练过期
    "minimum": 60,
}

DEFAULT_RECORDS: list[dict[str, Any]] = [
    {"id": 1, "name": "@", "type": "A", "data": "10.0.0.1", "ttl": 300},
    {"id": 2, "name": "@", "type": "NS", "data": "ns1.example.test.", "ttl": 3600},
    {"id": 3, "name": "ns1", "type": "A", "data": "10.0.0.2", "ttl": 300},
    {"id": 4, "name": "www", "type": "A", "data": "10.0.0.11", "ttl": 300},
    {"id": 5, "name": "mail", "type": "A", "data": "10.0.0.25", "ttl": 300},
]

_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}\.?$"
)
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

HEALTH_SERVING = "serving"          # 未到 refresh，正常
HEALTH_REFRESH_DUE = "refresh_due"  # 到 refresh 未核对：仍应答
HEALTH_EXPIRED = "expired"          # 过 expire：SERVFAIL
HEALTH_EMPTY = "empty"              # 尚无完整区域：SERVFAIL


def vt_text(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def clock_label(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%H:%M:%S")


def wall_text() -> str:
    return time.strftime("%H:%M:%S")


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "–"
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}时")
    if minutes:
        parts.append(f"{minutes}分")
    if secs or not parts:
        parts.append(f"{secs}秒")
    return "".join(parts)


def rel_name(name: str, zone: str = ZONE) -> str:
    """Normalize a user-entered name to a zone-relative label (`@` = apex)."""
    text = (name or "").strip().lower()
    if text.endswith("."):
        text = text[:-1]
    if text in ("", "@"):
        return "@"
    z = zone.lower()
    if text == z:
        return "@"
    if text.endswith("." + z):
        text = text[: -(len(z) + 1)]
    for label in text.split("."):
        if not _LABEL_RE.match(label):
            raise ValueError(f"非法名称: {name!r}（标签只能含字母、数字、连字符）")
    return text


def record_fqdn(rel: str, zone: str = ZONE) -> str:
    if rel == "@":
        return zone
    return f"{rel}.{zone}"


class TransferJob:
    """One chunked zone-transfer simulation."""

    def __init__(self, generation: int, target_serial: int, zone_snapshot: dict[str, Any],
                 chunk_interval: float):
        self.id = uuid.uuid4().hex[:8]
        self.generation = generation
        self.target_serial = target_serial
        self.zone = zone_snapshot  # pinned snapshot of the primary at sync time
        self.interval = chunk_interval

        soa = zone_snapshot["soa"]
        self.chunks: list[dict[str, str]] = [
            {"kind": "soa", "label": f"SOA 起始块 serial={soa['serial']}（AXFR 首块）"}
        ]
        for rec in zone_snapshot["records"]:
            self.chunks.append(
                {
                    "kind": "rr",
                    "label": (
                        f"{record_fqdn(rec['name'])} {rec['type']} {rec['data']} "
                        f"TTL {rec['ttl']}"
                    ),
                }
            )
        self.chunks.append(
            {"kind": "soa", "label": f"SOA 结束块 serial={soa['serial']}（AXFR 收尾）"}
        )

        self.total_chunks = len(self.chunks)
        self.chunks_done = 0
        self.status = "running"  # running | paused | interrupted | complete | failed
        self.current = self.chunks[0]["label"]
        self.error: str | None = None
        self.started_wall = time.time()
        self.finished_wall: float | None = None

        # resume gate: set = worker may advance; cleared while paused
        self.resume_gate = threading.Event()
        self.resume_gate.set()
        # interrupt latch
        self.interrupt_event = threading.Event()
        self.thread: threading.Thread | None = None

    def to_dict(self) -> dict[str, Any]:
        finished = self.finished_wall or time.time()
        return {
            "id": self.id,
            "status": self.status,
            "target_serial": self.target_serial,
            "total_chunks": self.total_chunks,
            "chunks_done": self.chunks_done,
            "percent": round(100.0 * self.chunks_done / self.total_chunks, 1),
            "current": self.current,
            "error": self.error,
            "started_text": time.strftime("%H:%M:%S", time.localtime(self.started_wall)),
            "finished_text": (
                time.strftime("%H:%M:%S", time.localtime(self.finished_wall))
                if self.finished_wall
                else None
            ),
            "elapsed_ms": int((finished - self.started_wall) * 1000),
        }


class DrillEngine:
    def __init__(self, chunk_interval: float = 0.7):
        self.lock = threading.RLock()
        self.chunk_interval = max(0.05, float(chunk_interval))
        self.logs: deque[dict[str, Any]] = deque(maxlen=200)
        self.log_seq = 0
        self.record_seq = 1
        self.generation = 0
        self.reset()

    # ------------------------------------------------------------------ reset
    def reset(self) -> dict[str, Any]:
        with self.lock:
            self.generation += 1
            # Cancel any transfer still running from a previous generation.
            old = self.__dict__.get("transfer")
            if isinstance(old, TransferJob) and old.status in ("running", "paused"):
                old.interrupt_event.set()
                old.resume_gate.set()

            self.now = ANCHOR_TS
            self.primary: dict[str, Any] = {
                "zone": ZONE,
                "soa": dict(DEFAULT_SOA),
                "records": [dict(r) for r in DEFAULT_RECORDS],
            }
            self.record_seq = max(r["id"] for r in DEFAULT_RECORDS) + 1
            self.secondary = self._fresh_secondary_locked(copy.deepcopy(self.primary))
            self.transfer: TransferJob | None = None
            self.last_check: dict[str, Any] | None = None
            self.logs.clear()
            self.log_seq = 0
            self._log_locked(
                "sys",
                "ok",
                f"演练就绪：主区/辅区 SOA serial 均为 {DEFAULT_SOA['serial']}，"
                "辅区持有上一份完整区域，UDP 5353 可直接应答。",
            )
            self._log_locked(
                "clock",
                "info",
                f"虚拟时钟锚定 {vt_text(self.now)}；默认 refresh={DEFAULT_SOA['refresh']}s、"
                f"expire={DEFAULT_SOA['expire']}s。",
            )
            return self.snapshot()

    def _fresh_secondary_locked(self, primary: dict[str, Any]) -> dict[str, Any]:
        soa = dict(primary["soa"])
        return {
            "committed": {
                "serial": int(soa["serial"]),
                "soa": soa,
                "records": copy.deepcopy(primary["records"]),
            },
            "last_refresh_at": self.now,
            "refresh_deadline": self.now + int(soa["refresh"]),
            "expires_at": self.now + int(soa["expire"]),
        }

    # ------------------------------------------------------------------ logs
    def _log_locked(self, category: str, level: str, msg: str) -> dict[str, Any]:
        self.log_seq += 1
        entry = {
            "id": self.log_seq,
            "category": category,
            "level": level,  # info | ok | warn | error
            "msg": msg,
            "vt": self.now,
            "vt_text": clock_label(self.now),
            "wt": wall_text(),
        }
        self.logs.append(entry)
        return entry

    def log(self, category: str, level: str, msg: str) -> None:
        with self.lock:
            self._log_locked(category, level, msg)

    # ------------------------------------------------------------------ clock
    def advance_clock(self, seconds: int) -> dict[str, Any]:
        try:
            step = int(seconds)
        except (TypeError, ValueError):
            raise ValueError("推进秒数必须是整数")
        if step <= 0:
            raise ValueError("推进秒数必须为正数")
        step = min(step, MAX_CLOCK_STEP)
        with self.lock:
            self.now += step
            self._log_locked(
                "clock", "info",
                f"虚拟时钟推进 +{format_duration(step)} → {vt_text(self.now)}",
            )
            health = self._health_locked()
            if health == HEALTH_EXPIRED:
                self._log_locked(
                    "dns", "error",
                    f"虚拟时间已超过 SOA expire 截止 {vt_text(self.secondary['expires_at'])}，"
                    "辅区对 A 查询将返回 SERVFAIL。",
                )
            elif health == HEALTH_REFRESH_DUE:
                self._log_locked(
                    "dns", "warn",
                    "已到达 refresh 时刻但尚未核对 SOA；辅区仍用上一份完整区域正常应答，"
                    "请发起同步续期。",
                )
            return self.snapshot()

    # ------------------------------------------------------------ primary edits
    def update_soa(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            soa = self.primary["soa"]
            text_fields = {
                "mname": ("MName", lambda v: self._check_domain(v)),
                "rname": ("RName", lambda v: self._check_domain(v)),
            }
            for key, (label, validator) in text_fields.items():
                if key in data and data[key] is not None:
                    value = str(data[key]).strip()
                    validator(value)
                    soa[key] = value
            int_fields = {
                "serial": (0, 4294967295),
                "refresh": (0, 2147483647),
                "retry": (0, 2147483647),
                "expire": (0, 2147483647),
                "minimum": (0, 2147483647),
            }
            changed: list[str] = []
            for key, (lo, hi) in int_fields.items():
                if key in data and data[key] is not None and str(data[key]) != "":
                    try:
                        value = int(data[key])
                    except (TypeError, ValueError):
                        raise ValueError(f"SOA {key} 必须是整数")
                    if not (lo <= value <= hi):
                        raise ValueError(f"SOA {key} 超出允许范围 [{lo}, {hi}]")
                    if soa[key] != value:
                        changed.append(f"{key}={value}")
                        soa[key] = value
            self._log_locked(
                "primary", "info",
                "模拟主区 SOA 已更新：" + ("，".join(changed) if changed else "无字段变化")
                + f"（当前 serial={soa['serial']}；定时器变更在下次整区提交/续期后对辅区生效）",
            )
            return self.snapshot()

    @staticmethod
    def _check_domain(value: str) -> str:
        if not value:
            raise ValueError("域名不能为空")
        if not _HOSTNAME_RE.match(value.rstrip(".")) and not value.endswith("."):
            # allow single-label? No — SOA names should be FQDN-ish.
            if not re.match(r"^[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.?$", value):
                raise ValueError(f"非法域名: {value!r}")
        return value

    def upsert_record(self, payload: dict[str, Any]) -> dict[str, Any]:
        rtype = str(payload.get("type", "A")).strip().upper()
        if rtype not in ("A", "NS"):
            raise ValueError("演练页仅支持 A 与 NS 记录")
        rel = rel_name(payload.get("name", ""))
        try:
            ttl = int(payload.get("ttl", 300))
        except (TypeError, ValueError):
            raise ValueError("TTL 必须是整数")
        if not (0 <= ttl <= 2147483647):
            raise ValueError("TTL 超出范围")
        data = str(payload.get("data", "")).strip()
        if rtype == "A":
            try:
                IPv4Address(data)
            except ValueError:
                raise ValueError(f"A 记录值必须是合法 IPv4 地址：{data!r}")
            data = str(IPv4Address(data))
        else:
            self._check_domain(data)
            if not data.endswith("."):
                data += "."

        with self.lock:
            rid = payload.get("id")
            if rid is not None and str(rid) != "":
                try:
                    rid_int = int(rid)
                except (TypeError, ValueError):
                    raise ValueError("记录 id 非法")
                for rec in self.primary["records"]:
                    if rec["id"] == rid_int:
                        rec.update({"name": rel, "type": rtype, "data": data, "ttl": ttl})
                        self._log_locked(
                            "primary", "info",
                            f"主区记录已修改：{record_fqdn(rel)} {rtype} {data} TTL {ttl}（记得发布新版本使 serial 变化）",
                        )
                        return self.snapshot()
                raise ValueError(f"记录 id={rid_int} 不存在")
            rid_int = self.record_seq
            self.record_seq += 1
            self.primary["records"].append(
                {"id": rid_int, "name": rel, "type": rtype, "data": data, "ttl": ttl}
            )
            self._log_locked(
                "primary", "info",
                f"主区新增记录：{record_fqdn(rel)} {rtype} {data} TTL {ttl}（记得发布新版本使 serial 变化）",
            )
            return self.snapshot()

    def delete_record(self, record_id: Any) -> dict[str, Any]:
        try:
            rid = int(record_id)
        except (TypeError, ValueError):
            raise ValueError("记录 id 非法")
        with self.lock:
            for i, rec in enumerate(self.primary["records"]):
                if rec["id"] == rid:
                    removed = self.primary["records"].pop(i)
                    self._log_locked(
                        "primary", "warn",
                        f"主区记录已删除：{record_fqdn(removed['name'])} {removed['type']} {removed['data']}",
                    )
                    return self.snapshot()
            raise ValueError(f"记录 id={rid} 不存在")

    def publish(self) -> dict[str, Any]:
        with self.lock:
            old = int(self.primary["soa"]["serial"])
            new = (old + 1) & 0xFFFFFFFF
            self.primary["soa"]["serial"] = new
            self._log_locked(
                "primary", "ok",
                f"主区发布新版本：SOA serial {old} → {new}。现在发起同步即可触发完整区域传送。",
            )
            return self.snapshot()

    # ------------------------------------------------------------- SOA / sync
    def _health_locked(self) -> str:
        committed = self.secondary["committed"]
        if committed is None:
            return HEALTH_EMPTY
        if self.now >= int(self.secondary["expires_at"]):
            return HEALTH_EXPIRED
        if self.now >= int(self.secondary["refresh_deadline"]):
            return HEALTH_REFRESH_DUE
        return HEALTH_SERVING

    def sync(self) -> dict[str, Any]:
        """SOA serial check + renewal / transfer start."""
        with self.lock:
            job = self.transfer
            if job is not None and job.status in ("running", "paused"):
                self._log_locked("sync", "warn", "已有传送任务进行中，本次同步不重复发起。")
                return {"action": "busy", "transfer": job.to_dict()}

            p_serial = int(self.primary["soa"]["serial"])
            committed = self.secondary["committed"]
            c_serial = int(committed["serial"]) if committed else None
            self.last_check = {
                "at": self.now,
                "text": vt_text(self.now),
                "primary_serial": p_serial,
                "secondary_serial": c_serial,
                "result": None,
            }
            self._log_locked(
                "sync", "info",
                f"核对 SOA 序列号：主区={p_serial}，辅区已提交={c_serial}。",
            )

            if c_serial is not None and p_serial == c_serial:
                self.last_check["result"] = "same-renewed"
                self._renew_locked()
                return {"action": "renewed"}

            if c_serial is None or p_serial > c_serial:
                self.last_check["result"] = "new-transfer"
                job = self._start_transfer_locked(p_serial)
                return {"action": "transfer-started", "transfer": job.to_dict()}

            self.last_check["result"] = "primary-older"
            self._log_locked(
                "sync", "warn",
                f"主区 serial={p_serial} 小于辅区 serial={c_serial}，演练不做回滚，仅记录。",
            )
            return {"action": "primary-older"}

    def _renew_locked(self) -> None:
        soa = self.secondary["committed"]["soa"]
        now = self.now
        self.secondary["last_refresh_at"] = now
        self.secondary["refresh_deadline"] = now + int(soa["refresh"])
        self.secondary["expires_at"] = now + int(soa["expire"])
        self._log_locked(
            "sync", "ok",
            f"主辅 SOA 序列号相同（{soa['serial']}）→ 核对通过，按 refresh/expire 续期："
            f"refresh 截止 {vt_text(self.secondary['refresh_deadline'])}，"
            f"expire 截止 {vt_text(self.secondary['expires_at'])}"
            f"（+{format_duration(soa['expire'])}）。",
        )

    def _start_transfer_locked(self, target_serial: int) -> TransferJob:
        snapshot_zone = copy.deepcopy(self.primary)
        job = TransferJob(self.generation, target_serial, snapshot_zone, self.chunk_interval)
        self.transfer = job
        thread = threading.Thread(target=self._transfer_worker, args=(job,), name="axfr-sim", daemon=True)
        job.thread = thread
        thread.start()
        return job

    # ---------------------------------------------------------- transfer controls
    def pause_transfer(self) -> dict[str, Any]:
        with self.lock:
            job = self.transfer
            if job is None or job.status not in ("running",):
                raise ValueError("当前没有处于传送中（running）的任务可暂停")
            job.resume_gate.clear()
            job.status = "paused"
            self._log_locked(
                "xfer", "warn",
                f"操作员暂停传送（任务 {job.id}，已收 {job.chunks_done}/{job.total_chunks} 块）："
                "进度冻结；UDP 仍按上一份完整区域应答。",
            )
            return self.snapshot()

    def resume_transfer(self) -> dict[str, Any]:
        with self.lock:
            job = self.transfer
            if job is None or job.status != "paused":
                raise ValueError("当前没有已暂停的传送任务可继续")
            job.resume_gate.set()
            job.status = "running"
            self._log_locked("xfer", "info", f"继续传送（任务 {job.id}），从第 {job.chunks_done + 1} 块开始。")
            return self.snapshot()

    def interrupt_transfer(self) -> dict[str, Any]:
        with self.lock:
            job = self.transfer
            if job is None or job.status not in ("running", "paused"):
                raise ValueError("当前没有进行中/已暂停的传送任务可中断")
            job.interrupt_event.set()
            job.resume_gate.set()  # wake a paused worker
            self._log_locked(
                "xfer", "error",
                f"操作员中断传送（任务 {job.id}）：已收 {job.chunks_done}/{job.total_chunks} 块，"
                "暂存的新区数据将丢弃，不会替换已提交区域；可点「重试断传」。",
            )
            return self.snapshot()

    def retry_transfer(self) -> dict[str, Any]:
        with self.lock:
            job = self.transfer
            if job is not None and job.status in ("running", "paused"):
                raise ValueError("传送仍在进行，请先暂停/中断或等待完成")
            if job is None:
                return self.sync()
            if job.status not in ("interrupted", "failed"):
                raise ValueError(f"任务状态为 {job.status}，无需重试；请直接发起 SOA 同步")
            self._log_locked("xfer", "info", f"重试断传（旧任务 {job.id} 状态 {job.status}，重新核对并传送）。")
            return self.sync()

    # ------------------------------------------------------------- transfer worker
    def _transfer_worker(self, job: TransferJob) -> None:
        try:
            self.log(
                "xfer", "info",
                f"AXFR 模拟开始（任务 {job.id}）：目标 serial={job.target_serial}，"
                f"共 {job.total_chunks} 块，块间隔 {job.interval:.1f}s；收齐前不触碰已提交区域。",
            )
            for idx, chunk in enumerate(job.chunks):
                if job.generation != self.generation:
                    return  # reset happened; old generation is abandoned

                # Pause gate: block here while paused.
                while not job.resume_gate.is_set():
                    with self.lock:
                        if job.status != "paused":
                            job.status = "paused"
                    if job.interrupt_event.wait(0.2):
                        self._finish_interrupted(job)
                        return
                    job.resume_gate.wait(0.2)

                if job.interrupt_event.is_set():
                    self._finish_interrupted(job)
                    return

                # Pace chunks (interruptible wait before delivering this chunk).
                if job.interrupt_event.wait(job.interval):
                    self._finish_interrupted(job)
                    return

                if job.generation != self.generation:
                    return

                with self.lock:
                    if job.interrupt_event.is_set():
                        self._finish_interrupted(job)
                        return
                    job.chunks_done = idx + 1
                    job.current = chunk["label"]
                    job.status = "running"
                    self._log_locked(
                        "xfer", "info",
                        f"收到数据块 {job.chunks_done}/{job.total_chunks}：{chunk['label']}",
                    )

            with self.lock:
                if job.interrupt_event.is_set():
                    self._finish_interrupted(job)
                    return
                self._commit_locked(job)
        except Exception as exc:  # pragma: no cover - defensive
            with self.lock:
                job.status = "failed"
                job.error = repr(exc)
                job.finished_wall = time.time()
                self._log_locked("xfer", "error", f"传送线程异常：{exc!r}")

    def _finish_interrupted(self, job: TransferJob) -> None:
        with self.lock:
            job.status = "interrupted"
            job.finished_wall = time.time()
            committed_serial = self.secondary["committed"]["serial"] if self.secondary["committed"] else None
            self._log_locked(
                "xfer", "warn",
                f"传送任务 {job.id} 已中断：进度停在 {job.chunks_done}/{job.total_chunks}，"
                f"暂存区已废弃；辅区继续服务上一份完整区域 serial={committed_serial}。"
                "点「重试断传」可重新发起。",
            )

    def _commit_locked(self, job: TransferJob) -> None:
        zone = job.zone
        soa = dict(zone["soa"])
        new_committed = {
            "serial": int(soa["serial"]),
            "soa": soa,
            "records": copy.deepcopy(zone["records"]),
        }
        # Whole-zone atomic replacement happens only here, after every chunk.
        self.secondary["committed"] = new_committed
        now = self.now
        self.secondary["last_refresh_at"] = now
        self.secondary["refresh_deadline"] = now + int(soa["refresh"])
        self.secondary["expires_at"] = now + int(soa["expire"])

        job.status = "complete"
        job.chunks_done = job.total_chunks
        job.current = "新区全部收齐，已整区替换并续期"
        job.finished_wall = time.time()
        self._log_locked(
            "xfer", "ok",
            f"新区收齐：serial={soa['serial']}，{len(zone['records'])} 条记录 → "
            f"整区替换上一份区域并按新 SOA 续期（expire 截止 {vt_text(self.secondary['expires_at'])}）；"
            "此后 UDP A 查询返回新区数据。",
        )

    # ------------------------------------------------------------- DNS serving
    def dns_lookup(self, qname: str, qtype: int) -> dict[str, Any]:
        """Answer from the committed zone, applying the expiry rule."""
        with self.lock:
            health = self._health_locked()
            q = (qname or "").strip().rstrip(".").lower()
            zone_lower = ZONE.lower()
            in_zone = q == zone_lower or q.endswith("." + zone_lower)

            if health in (HEALTH_EXPIRED, HEALTH_EMPTY):
                reason = "已超过 SOA expire" if health == HEALTH_EXPIRED else "尚无完整区域"
                self._log_locked(
                    "dns", "error",
                    f"UDP 查询 {qname} type={qtype} → SERVFAIL（辅区{reason}，"
                    "不能用残缺/过期数据应答）。",
                )
                return {"rcode": 2, "answers": [], "health": health, "in_zone": in_zone}

            committed = self.secondary["committed"]
            answers: list[dict[str, Any]] = []
            rcode = 0

            if qtype == 1:  # A
                for rec in committed["records"]:
                    if rec["type"] == "A" and record_fqdn(rec["name"]).lower().rstrip(".") == q:
                        answers.append({"type": 1, "ttl": int(rec["ttl"]), "value": rec["data"]})
                if not answers:
                    rcode = 3 if in_zone else 5  # NXDOMAIN inside zone / REFUSED outside
            elif qtype == 2:  # NS
                for rec in committed["records"]:
                    if rec["type"] == "NS" and record_fqdn(rec["name"]).lower().rstrip(".") == q:
                        answers.append({"type": 2, "ttl": int(rec["ttl"]), "value": rec["data"]})
                if not answers:
                    rcode = 3 if in_zone else 5
            elif qtype == 6:  # SOA (apex only in this single-zone drill)
                if q == zone_lower:
                    answers.append({"type": 6, "ttl": int(committed["soa"]["minimum"]),
                                    "value": dict(committed["soa"])})
                else:
                    rcode = 3
            else:
                # Other qtypes: NOERROR with empty answer (drill focuses on A).
                rcode = 0

            answer_desc = ",".join(str(a["value"]) for a in answers) or "无应答记录"
            rcode_name = {0: "NOERROR", 3: "NXDOMAIN", 5: "REFUSED"}.get(rcode, str(rcode))
            self._log_locked(
                "dns",
                "ok" if rcode == 0 else "warn",
                f"UDP 查询 {qname} type={qtype} → {rcode_name} {answer_desc}"
                f"（辅区健康度={health}，使用 serial={committed['serial']} 的完整区域）。",
            )
            return {"rcode": rcode, "answers": answers, "health": health, "in_zone": in_zone}

    # ------------------------------------------------------------- snapshot
    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            sec = self.secondary
            committed = sec["committed"]
            health = self._health_locked()
            return {
                "zone": ZONE,
                "clock": {"now": self.now, "text": vt_text(self.now)},
                "primary": copy.deepcopy(self.primary),
                "secondary": {
                    "committed_serial": committed["serial"] if committed else None,
                    "committed_soa": copy.deepcopy(committed["soa"]) if committed else None,
                    "committed_records": copy.deepcopy(committed["records"]) if committed else [],
                    "last_refresh_at": sec["last_refresh_at"],
                    "last_refresh_text": vt_text(sec["last_refresh_at"]),
                    "refresh_deadline": sec["refresh_deadline"],
                    "refresh_deadline_text": vt_text(sec["refresh_deadline"]),
                    "expires_at": sec["expires_at"],
                    "expires_at_text": vt_text(sec["expires_at"]),
                    "remaining_refresh": max(0, int(sec["refresh_deadline"]) - self.now),
                    "remaining_expire": int(sec["expires_at"]) - self.now,
                    "health": health,
                },
                "last_check": copy.deepcopy(self.last_check),
                "transfer": self.transfer.to_dict() if self.transfer is not None else None,
                "log": list(self.logs),
            }
