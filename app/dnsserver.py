"""Real UDP DNS service thread backed by the drill engine's committed zone."""
from __future__ import annotations

import logging
import socket
import threading

from . import dnswire
from .engine import DrillEngine

logger = logging.getLogger("dns-udp")


class DnsUdpServer:
    def __init__(self, engine: DrillEngine, host: str = "0.0.0.0", port: int = 5353):
        self.engine = engine
        self.host = host
        self.port = port
        self.sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.host, self.port))
        self.sock.settimeout(0.5)
        self._thread = threading.Thread(target=self._serve_loop, name="dns-udp", daemon=True)
        self._thread.start()
        logger.info("DNS UDP listener on %s:%s", self.host, self.port)

    def stop(self) -> None:
        self._stop.set()
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass

    def _serve_loop(self) -> None:
        assert self.sock is not None
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                logger.exception("UDP recv error")
                continue
            try:
                self._handle(data, addr)
            except Exception:
                logger.exception("failed handling DNS packet from %s", addr)

    def _handle(self, data: bytes, addr: tuple[str, int]) -> None:
        assert self.sock is not None
        try:
            message = dnswire.parse_dns_message(data)
        except Exception:
            logger.warning("malformed DNS packet from %s (%d bytes)", addr[0], len(data))
            return
        if not message["questions"]:
            return
        question = message["questions"][0]
        result = self.engine.dns_lookup(question["name"], question["qtype"])
        try:
            response = dnswire.build_response(
                data,
                answer_specs=result["answers"],
                rcode=result["rcode"],
                aa=bool(result.get("aa", True)),
                authority_specs=result.get("authorities") or [],
                additional_specs=result.get("additionals") or [],
            )
        except Exception:
            logger.exception("response build failed; sending SERVFAIL")
            response = dnswire.servfail_response(data)
        self.sock.sendto(response, addr)
