#!/usr/bin/env python3
"""Protocol demultiplexer for SlowDNS upstream (127.0.0.1:5358).

Routes accepted SlowDNS TCP streams by initial client bytes:
  - TLS ClientHello (0x16 0x03): terminates TLS using hap.pem or xray.crt/key;
    h2 ALPN routes to Nginx HTTP/2 (127.0.0.1:1013 with PROXY header), else HTTP (127.0.0.1:80).
  - Plaintext HTTP (GET/POST/HEAD/etc.): forwards to HTTP/WS frontend (127.0.0.1:80).
  - Cleartext HTTP/2 (PRI *): forwards to Nginx HTTP/2 (127.0.0.1:1013).
  - SOCKS5 greeting (0x05): forwards to hev-socks5-server (127.0.0.1:10800).
  - SSH- or silent within 2.0s: forwards to OpenSSH (127.0.0.1:22).
"""
import asyncio
import os
import signal
import socket
import ssl

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 5358
HAP_PEM = "/etc/haproxy/hap.pem"
XRAY_CRT = "/etc/xray/xray.crt"
XRAY_KEY = "/etc/xray/xray.key"
SSH_TARGET = ("127.0.0.1", 22)
HTTP_TARGET = ("127.0.0.1", 80)
H2_TARGET = ("127.0.0.1", 1013)
SOCKS5_TARGET = ("127.0.0.1", 10800)
PEEK_TIMEOUT = 2.0
BUF_SIZE = 65536

HTTP_PREFIXES = (
    b"GET ",
    b"POST",
    b"HEAD",
    b"PUT ",
    b"DELE",
    b"OPTI",
    b"PATC",
    b"CONN",
)

_ssl_ctx = None
_ssl_mtime = None
_active_tasks = set()


def get_ssl_ctx():
    global _ssl_ctx, _ssl_mtime
    if os.path.exists(HAP_PEM):
        mtime = ("hap", os.path.getmtime(HAP_PEM))
        if _ssl_ctx is None or mtime != _ssl_mtime:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(HAP_PEM)
            ctx.set_alpn_protocols(["http/1.1", "h2"])
            _ssl_ctx = ctx
            _ssl_mtime = mtime
        return _ssl_ctx
    if os.path.exists(XRAY_CRT) and os.path.exists(XRAY_KEY):
        mtime = ("xray", os.path.getmtime(XRAY_CRT), os.path.getmtime(XRAY_KEY))
        if _ssl_ctx is None or mtime != _ssl_mtime:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(XRAY_CRT, XRAY_KEY)
            ctx.set_alpn_protocols(["http/1.1", "h2"])
            _ssl_ctx = ctx
            _ssl_mtime = mtime
        return _ssl_ctx
    raise FileNotFoundError("No TLS certificate found at /etc/haproxy/hap.pem or /etc/xray/xray.crt")


def set_nodelay(sock):
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1048576)
    except OSError:
        pass


async def wait_readable(loop, sock, timeout):
    fd = sock.fileno()
    if fd < 0:
        return False
    fut = loop.create_future()

    def _on_read():
        try:
            loop.remove_reader(fd)
        except Exception:
            pass
        if not fut.done():
            fut.set_result(True)

    loop.add_reader(fd, _on_read)
    try:
        await asyncio.wait_for(fut, timeout=timeout)
        return True
    except asyncio.TimeoutError:
        try:
            loop.remove_reader(fd)
        except Exception:
            pass
        return False


async def peek_client(loop, sock):
    ready = await wait_readable(loop, sock, PEEK_TIMEOUT)
    if not ready:
        return b""
    try:
        return sock.recv(16, socket.MSG_PEEK)
    except BlockingIOError:
        return b""
    except OSError:
        return None


async def wrap_accepted_socket(loop, sock, ssl_ctx=None):
    reader = asyncio.StreamReader(limit=524288)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.connect_accepted_socket(
        lambda: protocol, sock, ssl=ssl_ctx
    )
    writer = asyncio.StreamWriter(transport, protocol, reader, loop)
    set_nodelay(writer.get_extra_info("socket"))
    return reader, writer


async def relay_one(src_reader, dst_writer):
    try:
        while True:
            data = await src_reader.read(BUF_SIZE)
            if not data:
                try:
                    dst_writer.write_eof()
                except Exception:
                    pass
                break
            dst_writer.write(data)
            await dst_writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError, ssl.SSLError):
        pass


async def bridge(c_reader, c_writer, u_reader, u_writer):
    t1 = asyncio.create_task(relay_one(c_reader, u_writer))
    t2 = asyncio.create_task(relay_one(u_reader, c_writer))
    try:
        _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        if pending:
            _, pending = await asyncio.wait(pending, timeout=1.0)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    finally:
        for t in (t1, t2):
            if not t.done():
                t.cancel()
        await asyncio.gather(t1, t2, return_exceptions=True)
        for w in (c_writer, u_writer):
            try:
                w.close()
            except Exception:
                pass


async def handle_client(loop, client_sock):
    c_writer = None
    u_writer = None
    try:
        client_sock.setblocking(False)
        set_nodelay(client_sock)
        peek = await peek_client(loop, client_sock)
        if peek is None:
            client_sock.close()
            return

        is_tls = len(peek) >= 2 and peek[0] == 0x16 and peek[1] == 0x03
        if is_tls:
            ctx = get_ssl_ctx()
            c_reader, c_writer = await wrap_accepted_socket(loop, client_sock, ssl_ctx=ctx)
            ssl_obj = c_writer.get_extra_info("ssl_object")
            alpn = ssl_obj.selected_alpn_protocol() if ssl_obj else None
            if alpn == "h2":
                target = H2_TARGET
                send_proxy = True
            else:
                target = HTTP_TARGET
                send_proxy = False
        else:
            c_reader, c_writer = await wrap_accepted_socket(loop, client_sock, ssl_ctx=None)
            if peek.startswith(b"PRI "):
                target = H2_TARGET
                send_proxy = True
            elif peek.startswith(HTTP_PREFIXES):
                target = HTTP_TARGET
                send_proxy = False
            elif len(peek) >= 3 and peek[0] == 0x05 and 1 <= peek[1] <= 8 and len(peek) >= 2 + peek[1]:
                target = SOCKS5_TARGET
                send_proxy = False
            else:
                target = SSH_TARGET
                send_proxy = False

        u_reader, u_writer = await asyncio.open_connection(*target)
        set_nodelay(u_writer.get_extra_info("socket"))
        if send_proxy:
            u_writer.write(b"PROXY TCP4 127.0.0.1 127.0.0.1 0 443\r\n")
            await u_writer.drain()

        await bridge(c_reader, c_writer, u_reader, u_writer)
    except (ConnectionError, OSError, ssl.SSLError, asyncio.CancelledError, FileNotFoundError):
        pass
    except Exception as exc:
        print(f"demux error: {type(exc).__name__}: {exc}", flush=True)
    finally:
        if c_writer is not None:
            try:
                c_writer.close()
            except Exception:
                pass
        else:
            try:
                client_sock.close()
            except Exception:
                pass
        if u_writer is not None:
            try:
                u_writer.close()
            except Exception:
                pass


def spawn_client_task(loop, client_sock):
    task = asyncio.create_task(handle_client(loop, client_sock))
    _active_tasks.add(task)
    task.add_done_callback(_active_tasks.discard)


async def serve():
    loop = asyncio.get_running_loop()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(1024)
    srv.setblocking(False)
    print(f"slowdns-demux listening on {LISTEN_HOST}:{LISTEN_PORT}", flush=True)

    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    async def accept_loop():
        while not stop_event.is_set():
            client_sock, _ = await loop.sock_accept(srv)
            spawn_client_task(loop, client_sock)

    task = asyncio.create_task(accept_loop())
    await stop_event.wait()
    task.cancel()
    srv.close()
    for t in list(_active_tasks):
        t.cancel()
    if _active_tasks:
        await asyncio.gather(*_active_tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(serve())
