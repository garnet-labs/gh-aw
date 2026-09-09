#!/usr/bin/env python3
"""Real, local-only DNS/HTTP fixtures and HTTP-over-Squid client.

Resolver JSONL is ground truth, never Garnet. No DNS forwarding, Internet
destinations, private endpoints, packet capture, or shell execution.
"""
import argparse
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import threading
import time

ADDR = {"primary": "127.77.0.53", "fallback": "127.77.0.54",
        "http": "127.77.0.80", "squid": "127.77.0.10", "client": "127.77.0.20"}
ROOT = Path(os.environ.get("EVIDENCE_ROOT", "/evidence"))
LOCK = threading.Lock()
BODY = b"landon-local-http-fixture-v1\n"


def log(partition, filename, **data):
    dest = ROOT / partition / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    record = {"wall_ns": time.time_ns(), "mono_ns": time.monotonic_ns(), **data}
    with LOCK, dest.open("a") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


def parse_question(packet):
    if len(packet) < 12:
        raise ValueError("short DNS header")
    ident, flags, count, _, _, _ = struct.unpack("!6H", packet[:12])
    if count != 1 or flags & 0x8000:
        raise ValueError("expected exactly one query")
    cursor, labels = 12, []
    while True:
        if cursor >= len(packet):
            raise ValueError("truncated name")
        n = packet[cursor]
        cursor += 1
        if n == 0:
            break
        if n > 63 or cursor + n > len(packet):
            raise ValueError("invalid/unexpected compressed question")
        labels.append(packet[cursor:cursor+n].decode("ascii").lower())
        cursor += n
    if cursor + 4 > len(packet):
        raise ValueError("truncated qtype")
    qtype, qclass = struct.unpack("!HH", packet[cursor:cursor+4])
    return ident, flags, ".".join(labels), qtype, qclass, packet[12:cursor+4]


def reply(packet, state, role):
    ident, flags, name, qtype, qclass, question = parse_question(packet)
    action = "answer"
    if state["scenario"] == "silent" and role == "primary":
        action = "drop"
    if state["scenario"] == "transient" and not state.get("recovered", False):
        action = "servfail"
    allowed = name.endswith(".allowed.replay.test") or name == "denied.replay.test"
    rcode = 2 if action == "servfail" else (0 if allowed else 3)
    answer = b""
    if action == "answer" and allowed and qtype == 1 and qclass == 1:
        answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 1, 4) + socket.inet_aton(ADDR["http"])
    response = struct.pack("!6H", ident, 0x8080 | (flags & 0x0100) | rcode,
                           1, int(bool(answer)), 0, 0) + question + answer
    event = {"query_id": ident, "qname": name, "qtype": qtype, "qclass": qclass,
             "action": action, "rcode": None if action == "drop" else rcode,
             "answer_ipv4": ADDR["http"] if answer else None,
             "query_sha256": hashlib.sha256(packet).hexdigest(),
             "response_hex": None if action == "drop" else response.hex()}
    return None if action == "drop" else response, event


def dns(role):
    def handle(packet, peer, transport):
        state = json.loads((ROOT / "control.json").read_text())
        response, event = reply(packet, state, role)
        log("ground-truth", role + ".jsonl", resolver=role, peer=list(peer),
            transport=transport, recovered=state.get("recovered", False), **event)
        return response, event

    class UDP(socketserver.BaseRequestHandler):
        def handle(self):
            packet, sock = self.request
            try:
                response, event = handle(packet, self.client_address, "udp")
                if response:
                    sock.sendto(response, self.client_address)
                    log("ground-truth", role + ".jsonl", event="response_sent",
                        query_id=event["query_id"], qname=event["qname"],
                        qtype=event["qtype"], rcode=event["rcode"])
            except Exception as e:
                log("ground-truth", role + ".jsonl", error=str(e))

    class TCP(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            def exact(n):
                data = b""
                while len(data) < n:
                    part = self.request.recv(n-len(data))
                    if not part:
                        raise ValueError("short TCP DNS frame")
                    data += part
                return data
            try:
                size = struct.unpack("!H", exact(2))[0]
                response, event = handle(exact(size), self.client_address, "tcp")
                if response:
                    self.request.sendall(struct.pack("!H", len(response)) + response)
                    log("ground-truth", role + ".jsonl", event="response_sent",
                        query_id=event["query_id"], qname=event["qname"],
                        qtype=event["qtype"], rcode=event["rcode"])
            except Exception as e:
                log("ground-truth", role + ".jsonl", error=str(e))

    class TCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
    udp = socketserver.ThreadingUDPServer((ADDR[role], 53), UDP)
    tcp = TCPServer((ADDR[role], 53), TCP)
    log("ground-truth", role + ".jsonl", event="ready", address=ADDR[role], port=53)
    threading.Thread(target=tcp.serve_forever, daemon=True).start()
    udp.serve_forever()


class LocalHTTPServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind normally performs reverse DNS for its name.
        # The synthetic endpoint has a fixed identity and must not do that.
        socketserver.TCPServer.server_bind(self)
        self.server_name = "http.replay.test"
        self.server_port = self.server_address[1]


def serve_http():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            log("ground-truth", "http.jsonl", host=self.headers.get("Host"),
                path=self.path, peer=list(self.client_address))
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(BODY)

        def log_message(self, *_):
            pass
    server = LocalHTTPServer((ADDR["http"], 80), Handler)
    log("ground-truth", "http.jsonl", event="ready",
        address=server.server_address[0], port=server.server_address[1])
    server.serve_forever()


def request(host, request_id, timeout=35):
    start = time.monotonic_ns()
    wall = time.time_ns()
    record = {"request_id": request_id, "hostname": host, "start_mono_ns": start,
              "start_wall_ns": wall, "timeout_seconds": timeout}
    connection = http.client.HTTPConnection(ADDR["squid"], 3128, timeout=timeout,
                                            source_address=(ADDR["client"], 0))
    try:
        connection.request("GET", f"http://{host}/{request_id}",
                           headers={"Host": host, "Connection": "close",
                                    "User-Agent": "landon-dns-replay/1"})
        response = connection.getresponse()
        body = response.read(1048576)
        record.update(status=response.status, body_sha256=hashlib.sha256(body).hexdigest(),
                      fixture_body=body == BODY, headers=dict(response.getheaders()))
    except (OSError, http.client.HTTPException) as e:
        record.update(status=None, error=type(e).__name__ + ": " + str(e))
    finally:
        connection.close()
    record["elapsed_seconds"] = (time.monotonic_ns()-start) / 1e9
    log("client", "requests.jsonl", **record)
    return record


def client(scenario):
    # Readiness opens TCP only: it does not prime DNS or Squid's name cache.
    for _ in range(100):
        try:
            with socket.create_connection((ADDR["squid"], 3128), timeout=.1):
                break
        except OSError:
            time.sleep(.1)
    else:
        raise RuntimeError("Squid did not start in 10 seconds")
    log("client", "timeline.jsonl", event="case_start", scenario=scenario)
    request("denied.replay.test", "denied-before", 3)
    first = request(f"{scenario}.allowed.replay.test", "allowed-first")
    if scenario == "transient":
        # Both resolvers initially SERVFAIL; otherwise the healthy fallback
        # could mask negative-cache behavior. Recovery follows first outcome.
        state = {"scenario": scenario, "recovered": True}
        temp = ROOT / "control.tmp"
        temp.write_text(json.dumps(state))
        os.replace(temp, ROOT / "control.json")
        log("ground-truth", "controller.jsonl", event="recovery_enabled",
            first_request_status=first["status"])
        until = time.monotonic() + 75
        for attempt in range(76):
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            r = request(f"{scenario}.allowed.replay.test", f"recovery-{attempt}",
                        min(12, remaining))
            request("denied.replay.test", f"denied-recovery-{attempt}", 3)
            if r.get("status") == 200 and r.get("fixture_body"):
                break
            time.sleep(min(1, max(0, until-time.monotonic())))
    request("denied.replay.test", "denied-after", 3)
    log("client", "timeline.jsonl", event="case_end", scenario=scenario)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["primary", "fallback", "http", "client"])
    parser.add_argument("--scenario", choices=["healthy", "silent", "transient", "denied"])
    args = parser.parse_args()
    if args.role in ("primary", "fallback"):
        dns(args.role)
    elif args.role == "http":
        serve_http()
    else:
        client(args.scenario)
