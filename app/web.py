"""Flask web console + JSON API for the secondary-DNS drill."""
from __future__ import annotations

import os
import socket
import time
from typing import Any

from flask import Flask, jsonify, render_template, request

from . import dnswire
from .engine import DrillEngine


def create_app(engine: DrillEngine) -> Flask:
    app = Flask(__name__)
    app.json.ensure_ascii = False

    dns_port = int(os.environ.get("DNS_PORT", "5353"))
    dns_listen_host = os.environ.get("DNS_HOST", "0.0.0.0")
    # The web backend sends real UDP packets to the local DNS service.
    dns_query_host = os.environ.get("DNS_QUERY_TARGET", "127.0.0.1")
    web_port = int(os.environ.get("WEB_PORT", "8000"))

    def state_payload() -> dict[str, Any]:
        payload = engine.snapshot()
        payload["config"] = {
            "zone": payload["zone"],
            "web_port": web_port,
            "dns_port": dns_port,
            "dns_listen": f"udp://{dns_listen_host}:{dns_port}",
            "dns_query_target": f"{dns_query_host}:{dns_port}",
        }
        return payload

    # ------------------------------------------------------------ pages
    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/healthz")
    def healthz() -> Any:
        return jsonify({"ok": True, "virtual_now": engine.now, "dns_port": dns_port})

    # ------------------------------------------------------------ state
    @app.get("/api/state")
    def api_state() -> Any:
        return jsonify(state_payload())

    # ------------------------------------------------------------ clock
    @app.post("/api/clock/advance")
    def clock_advance() -> Any:
        body = request.get_json(silent=True) or {}
        engine.advance_clock(body.get("seconds", 0))
        return jsonify(state_payload())

    @app.post("/api/clock/reset")
    def clock_reset() -> Any:
        engine.reset()
        return jsonify(state_payload())

    # ------------------------------------------------------------ primary zone
    @app.post("/api/primary/soa")
    def primary_soa() -> Any:
        body = request.get_json(silent=True) or {}
        engine.update_soa(body)
        return jsonify(state_payload())

    @app.post("/api/primary/record")
    def primary_record() -> Any:
        body = request.get_json(silent=True) or {}
        engine.upsert_record(body)
        return jsonify(state_payload())

    @app.post("/api/primary/record/delete")
    def primary_record_delete() -> Any:
        body = request.get_json(silent=True) or {}
        engine.delete_record(body.get("id"))
        return jsonify(state_payload())

    @app.post("/api/primary/publish")
    def primary_publish() -> Any:
        engine.publish()
        return jsonify(state_payload())

    # ------------------------------------------------------------ sync / transfer
    @app.post("/api/sync")
    def sync() -> Any:
        engine.sync()
        return jsonify(state_payload())

    @app.post("/api/transfer/pause")
    def transfer_pause() -> Any:
        engine.pause_transfer()
        return jsonify(state_payload())

    @app.post("/api/transfer/resume")
    def transfer_resume() -> Any:
        engine.resume_transfer()
        return jsonify(state_payload())

    @app.post("/api/transfer/interrupt")
    def transfer_interrupt() -> Any:
        engine.interrupt_transfer()
        return jsonify(state_payload())

    @app.post("/api/transfer/retry")
    def transfer_retry() -> Any:
        engine.retry_transfer()
        return jsonify(state_payload())

    # ------------------------------------------------------------ real UDP query
    @app.route("/api/dns/query", methods=["GET", "POST"])
    def dns_query_api() -> Any:
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            name = body.get("name") or request.args.get("name")
            qtype_raw = body.get("type") or request.args.get("type") or "A"
        else:
            name = request.args.get("name")
            qtype_raw = request.args.get("type", "A")

        if not name:
            return jsonify({"error": "缺少查询名称 name"}), 400

        qtype_text = str(qtype_raw).strip().upper()
        qtype = dnswire.TYPE_NUMBERS.get(qtype_text)
        if qtype is None and qtype_text.isdigit():
            qtype = int(qtype_text)
        if qtype is None:
            return jsonify({"error": f"不支持的查询类型: {qtype_raw}"}), 400

        try:
            packet = dnswire.build_query(str(name), qtype)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.0)
            started = time.perf_counter()
            sock.sendto(packet, (dns_query_host, dns_port))
            data, _ = sock.recvfrom(4096)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            sock.close()
            message = dnswire.parse_dns_message(data)
        except ValueError as exc:
            return jsonify({"error": f"查询报文构造失败: {exc}"}), 400
        except socket.timeout:
            return jsonify({"error": f"UDP {dns_query_host}:{dns_port} 查询超时（DNS 服务未运行？）"}), 504
        except OSError as exc:
            return jsonify({"error": f"UDP 查询失败: {exc}"}), 502

        return jsonify(
            {
                "query": {"name": name, "type": dnswire.TYPE_NAMES.get(qtype, str(qtype))},
                "server": f"{dns_query_host}:{dns_port}",
                "elapsed_ms": round(elapsed_ms, 2),
                "rcode": message["rcode"],
                "rcode_name": message["rcode_name"],
                "aa": message["aa"],
                "answers": message["answers"],
                "authorities": message["authorities"],
                "additionals": message["additionals"],
            }
        )

    # ------------------------------------------------------------ errors
    @app.errorhandler(ValueError)
    def handle_value_error(exc: ValueError) -> Any:
        return jsonify({"error": str(exc)}), 400

    @app.errorhandler(404)
    def handle_404(_exc: Any) -> Any:
        if request.path.startswith("/api/"):
            return jsonify({"error": "not found"}), 404
        return render_template("index.html"), 404

    return app
