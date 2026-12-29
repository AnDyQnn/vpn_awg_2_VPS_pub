"""DNS proxy: real loopback UDP/TCP upstream, no external DNS or production data."""
import asyncio
import array
import struct
import socket
import sys
from pathlib import Path

local = Path(__file__).resolve().parents[2] / "VPS_RU" / "ru_wg_api" if len(Path(__file__).resolve().parents) >= 3 else Path("/app")
sys.path.insert(0, str(local if local.is_dir() else Path("/app")))
import dnsfilter


def query(name, qtype=1):
    question = b"".join(bytes([len(part)]) + part.encode("ascii") for part in name.split("."))
    return struct.pack("!HHHHHH", 0x271A, 0x100, 1, 0, 0, 0) + question + b"\x00" + struct.pack("!HH", qtype, 1)


def response(q, truncated, rcode=0):
    flags = (0x8380 if truncated else 0x8180) | rcode
    count = 0 if truncated or rcode else 40
    rr = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + b"\xc0\x00\x02\x01"
    return q[:2] + struct.pack("!HHHHH", flags, 1, count, 0, 0) + q[12:] + rr * count


class UpstreamUdp(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        name = dnsfilter.parse_question(data)[0]
        if name == "timeout.example.test":
            return
        if name == "fallback.example.test":
            self.transport.sendto(response(data, False, 2), addr)
        elif name == "missing.example.test":
            self.transport.sendto(response(data, False, 3), addr)
        else:
            self.transport.sendto(response(data, True), addr)


async def upstream_tcp(reader, writer):
    try:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
        q = await reader.readexactly(length)
        if dnsfilter.parse_question(q)[0] in ("unavailable.example.test", "both-broken.example.test"):
            return  # upstream closes without an answer
        name = dnsfilter.parse_question(q)[0]
        r = response(q, False, {"fallback.example.test": 2, "missing.example.test": 3}.get(name, 0))
        writer.write(struct.pack("!H", len(r)) + r)
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def secondary_tcp(reader, writer):
    try:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
        q = await reader.readexactly(length)
        if dnsfilter.parse_question(q)[0] == "both-broken.example.test":
            return
        r = response(q, False)
        writer.write(struct.pack("!H", len(r)) + r)
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


class SecondaryUdp(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.transport.sendto(response(data, False), addr)


async def udp_query(port, q):
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.setblocking(False)
        await loop.sock_connect(client, ("127.0.0.1", port))
        await loop.sock_sendall(client, q)
        return await asyncio.wait_for(loop.sock_recv(client, 4096), 5)


async def tcp_query(port, q):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(struct.pack("!H", len(q)) + q)
        await writer.drain()
        length = struct.unpack("!H", await asyncio.wait_for(reader.readexactly(2), 5))[0]
        return await asyncio.wait_for(reader.readexactly(length), 5)
    finally:
        writer.close()
        await writer.wait_closed()


async def main():
    loop = asyncio.get_running_loop()
    upstream = await asyncio.start_server(upstream_tcp, "127.0.0.1", 0)
    port = upstream.sockets[0].getsockname()[1]
    udp, _ = await loop.create_datagram_endpoint(UpstreamUdp, local_addr=("127.0.0.1", port))
    dnsfilter.NAMES.maybe_reload = lambda: None
    dnsfilter.FILTERS.maybe_reload = lambda: None
    dnsfilter.NAMES.upstreams = {"127.0.0.1": f"127.0.0.1:{port}"}
    secondary_server = await asyncio.start_server(secondary_tcp, "127.0.0.1", 0)
    fallback_port = secondary_server.sockets[0].getsockname()[1]
    secondary, _ = await loop.create_datagram_endpoint(SecondaryUdp, local_addr=("127.0.0.1", fallback_port))
    dnsfilter.NAMES.fallbacks = {"127.0.0.1": f"127.0.0.1:{fallback_port}"}
    dnsfilter.FILTERS.common = ["ads"]
    dnsfilter.FILTERS.domains["ads"] = array.array("q", [dnsfilter._fingerprint("ads.example.test")])
    proxy = await asyncio.start_server(dnsfilter.handle_tcp, "127.0.0.1", 0)
    proxy_port = proxy.sockets[0].getsockname()[1]
    proxy_udp, _ = await loop.create_datagram_endpoint(dnsfilter.DnsProtocol, local_addr=("127.0.0.1", proxy_port))
    checks = []
    try:
        q = query("example.test")
        udp_reply = await udp_query(proxy_port, q)
        checks.append(("UDP truncation is preserved", udp_reply == response(q, True)))
        reply = await tcp_query(proxy_port, q)
        checks.append(("TCP returns full upstream answer", reply == response(q, False)))
        blocked = await tcp_query(proxy_port, query("ads.example.test"))
        checks.append(("Ads remain blocked over TCP", blocked[-4:] == bytes(map(int, dnsfilter.BLOCK_IP.split(".")))))
        v6 = await tcp_query(proxy_port, query("example.test", 28))
        checks.append(("AAAA remains empty NOERROR", struct.unpack("!HHHHHH", v6[:12])[1:4] == (0x8180, 1, 0)))
        failure = await tcp_query(proxy_port, query("both-broken.example.test"))
        checks.append(("Both broken TCP upstreams give SERVFAIL", struct.unpack("!H", failure[2:4])[0] & 15 == 2))
        dnsfilter.FILTERS.allow_common = {"ads.example.test"}
        permitted = await tcp_query(proxy_port, query("ads.example.test"))
        checks.append(("Explicit allow still overrides ads over TCP", permitted == response(query("ads.example.test"), False)))
        for name in ("fallback.example.test", "timeout.example.test"):
            q = query(name)
            checks.append((name + " uses configured secondary", await udp_query(proxy_port, q) == response(q, False)))
        for name in ("fallback.example.test", "unavailable.example.test"):
            q = query(name)
            checks.append((name + " uses configured TCP secondary", await tcp_query(proxy_port, q) == response(q, False)))
        q = query("missing.example.test")
        checks.append(("UDP NXDOMAIN does not fail over", await udp_query(proxy_port, q) == response(q, False, 3)))
        checks.append(("TCP NXDOMAIN does not fail over", await tcp_query(proxy_port, q) == response(q, False, 3)))
        dnsfilter.NAMES.fallbacks.clear()
        q = query("fallback.example.test")
        checks.append(("Old single-resolver config still works", await tcp_query(proxy_port, q) == response(q, False, 2)))
        for name, ok in checks:
            print(("PASS" if ok else "ПРОВАЛ") + ": " + name)
        print("ВСЁ ПРОШЛО" if all(ok for _, ok in checks) else "ЕСТЬ ПРОВАЛЫ")
        return 0 if all(ok for _, ok in checks) else 1
    finally:
        secondary.close()
        secondary_server.close()
        await secondary_server.wait_closed()
        proxy_udp.close()
        proxy.close()
        upstream.close()
        udp.close()
        await proxy.wait_closed()
        await upstream.wait_closed()


sys.exit(asyncio.run(main()))
