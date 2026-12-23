#!/usr/bin/env python3
"""TCP stream <-> ZIVPN UDP (127.0.0.1:5667) datagram bridge for dnstt with AQM tail-drop."""
import asyncio
import socket
import struct

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 5359
ZIVPN_UDP_TARGET = ("127.0.0.1", 5667)
STREAM_MAGIC = b"ZVPN"
MAX_DGRAM_SIZE = 4096
MAX_TCP_WRITE_BUFFER = 24576
IDLE_TIMEOUT_SEC = 300.0


class UdpRelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, tcp_writer: asyncio.StreamWriter, loop: asyncio.AbstractEventLoop):
        self.tcp_writer = tcp_writer
        self.loop = loop
        self.transport = None
        self.closed = False

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr):
        if self.closed or not data or len(data) > MAX_DGRAM_SIZE:
            return
        try:
            if self.tcp_writer.transport.get_write_buffer_size() > MAX_TCP_WRITE_BUFFER:
                return
            frame = struct.pack("!H", len(data)) + data
            self.tcp_writer.write(frame)
        except Exception:
            self.close()

    def error_received(self, exc):
        self.close()

    def connection_lost(self, exc):
        self.closed = True

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass


async def handle_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    loop = asyncio.get_running_loop()
    udp_proto = None
    udp_transport = None
    try:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass

        magic = await asyncio.wait_for(reader.readexactly(4), timeout=15.0)
        if magic != STREAM_MAGIC:
            return

        udp_transport, udp_proto = await loop.create_datagram_endpoint(
            lambda: UdpRelayProtocol(writer, loop),
            remote_addr=ZIVPN_UDP_TARGET,
        )

        while True:
            hdr = await asyncio.wait_for(reader.readexactly(2), timeout=IDLE_TIMEOUT_SEC)
            (dlen,) = struct.unpack("!H", hdr)
            if dlen <= 0 or dlen > MAX_DGRAM_SIZE:
                break
            pkt = await asyncio.wait_for(reader.readexactly(dlen), timeout=30.0)
            if udp_proto.closed:
                break
            udp_transport.sendto(pkt)
            if writer.transport.get_write_buffer_size() > 32768:
                await writer.drain()
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        if udp_proto is not None:
            udp_proto.close()
        elif udp_transport is not None:
            try:
                udp_transport.close()
            except Exception:
                pass
        try:
            writer.close()
        except Exception:
            pass


async def main():
    server = await asyncio.start_server(handle_stream, LISTEN_HOST, LISTEN_PORT, reuse_address=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
