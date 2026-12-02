"""Entry point: start the UDP DNS service thread and the Flask console."""
from __future__ import annotations

import logging
import os

from app.dnsserver import DnsUdpServer
from app.engine import DrillEngine
from app.web import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    chunk_interval = float(os.environ.get("TRANSFER_CHUNK_INTERVAL", "0.7"))
    engine = DrillEngine(chunk_interval=chunk_interval)

    dns_host = os.environ.get("DNS_HOST", "0.0.0.0")
    dns_port = int(os.environ.get("DNS_PORT", "5353"))
    dns_server = DnsUdpServer(engine, host=dns_host, port=dns_port)
    dns_server.start()

    app = create_app(engine)
    web_port = int(os.environ.get("WEB_PORT", "8000"))

    print("=" * 64)
    print(" 单区辅 DNS 演练台已启动")
    print(f"   演练控制台 : http://localhost:{web_port}")
    print(f"   DNS UDP    : {dns_host}:{dns_port}  (zone {engine.snapshot()['zone']})")
    print(f"   传送块间隔 : {chunk_interval}s")
    print("=" * 64)

    try:
        app.run(host="0.0.0.0", port=web_port, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        dns_server.stop()


if __name__ == "__main__":
    main()
