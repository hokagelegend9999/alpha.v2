#!/usr/bin/env python3
import base64
import select
import socket
import struct
import json as _json
import os as _os
import subprocess as _sub
import time
from collections import defaultdict, deque


def _encode_wire(domain_str):
    out = bytearray()
    for part in domain_str.strip(".").split("."):
        b = part.encode("ascii", "ignore")
        if b:
            out.append(len(b))
            out.extend(b)
    out.append(0)
    return bytes(out)


def _load_bridge_cfg():
    cfg = {}
    if _os.path.exists("/etc/slowdns/bridge.json"):
        try:
            with open("/etc/slowdns/bridge.json", "r", encoding="utf-8") as f:
                cfg = _json.load(f)
        except Exception:
            cfg = {}
    listen_ip = cfg.get("listen_ip", "").strip()
    if not listen_ip:
        try:
            out = _sub.check_output(["ip", "-4", "route", "get", "1.1.1.1"], text=True, timeout=3)
            toks = out.split()
            for i, tok in enumerate(toks):
                if tok == "src" and i + 1 < len(toks):
                    listen_ip = toks[i + 1]
                    break
        except Exception:
            listen_ip = "0.0.0.0"
    pub_ip = cfg.get("public_ip", "").strip() or listen_ip
    ns_dom = cfg.get("ns_domain", "").strip()
    if not ns_dom:
        for p in ("/etc/xray/dns", "/root/nsdomain"):
            if _os.path.exists(p):
                with open(p, "r", encoding="utf-8") as f:
                    ns_dom = f.read().strip()
                if ns_dom:
                    break
    if not ns_dom:
        ns_dom = "dns.hokagelegend.net"
    parts = [p.lower() for p in ns_dom.strip(".").split(".") if p]
    parent = ".".join(parts[1:]) if len(parts) >= 2 else ns_dom
    ns_host = cfg.get("ns_host") or f"ns.{parent}"
    alt_ns = cfg.get("alt_ns_domain") or (
        f"dnstt-{parts[0][4:]}.{parent}" if parts and parts[0].startswith("dns-") else f"dnstt.{parent}"
    )
    return (
        (listen_ip, 53),
        socket.inet_aton(pub_ip),
        [p.encode() for p in parts],
        [p.encode() for p in alt_ns.lower().split(".") if p],
        [p.encode() for p in ns_host.lower().split(".") if p],
        _encode_wire(ns_host),
        _encode_wire(f"hostmaster.{parent}"),
    )


LISTEN_ADDR, VPS_IP_BYTES, SG_ZONE_LABELS, ALT_DNSTT_ZONE_LABELS, NS_LABELS, NS_WIRE, HOSTMASTER_WIRE = _load_bridge_cfg()
DNSTT_ADDR = ("127.0.0.1", 5353)
ZIVPN_DNSTT_ADDR = ("127.0.0.1", 5355)
HC_ADDR = ("127.0.0.1", 5354)
DNSKEY_PREFIX_WIRE = b"\x06dnskey\x07eprodev\x03org\x00"
DNSTT_MAGIC = b"\xd7\x71\x5a"
ZIVPN_MAGIC = b"\xd7\x71\x5b"

MAX_RRS_PER_PKT = 34
CHUNK_SIZE = 12
MAX_STREAM_PAYLOAD = 1130
STREAM_QUEUE_MAX = 1024
UDP_SOCK_BUF = 4 * 1024 * 1024
HOLD_EMPTY_SEC = 0.015
HOLD_QUEUED_SEC = 0.001
PENDING_TTL = 3.0
OPT_WIRE = b"\x00\x00\x29\x04\xd0\x00\x00\x00\x00\x00\x00"


def safe_sendto(sock, payload, addr):
    try:
        if addr and len(addr) >= 2 and addr[1] == 0:
            return
        sock.sendto(payload, addr)
    except OSError:
        pass


def parse_qname(buf, pos):
    labels = []
    limit = len(buf)
    steps = 0
    while pos < limit and steps < 128:
        l = buf[pos]
        if l == 0:
            return labels, pos + 1
        if (l & 0xC0) == 0xC0:
            return labels, pos + 2
        labels.append(buf[pos + 1 : pos + 1 + l].lower())
        pos += 1 + l
        steps += 1
    raise ValueError("bad dns name")


def skip_dns_name(buf, pos):
    _, end = parse_qname(buf, pos)
    return end


def ensure_edns_1232(pkt):
    if len(pkt) < 12:
        return pkt
    qd, an, ns, ar = struct.unpack("!HHHH", pkt[4:12])
    p = 12
    for _ in range(qd):
        p = skip_dns_name(pkt, p) + 4
    if ar == 0 and an == 0 and ns == 0:
        out = bytearray(pkt[:p])
        out[10:12] = b"\x00\x01"
        out.extend(OPT_WIRE)
        return bytes(out)
    out = bytearray(pkt)
    cur = p
    for _ in range(an + ns):
        cur = skip_dns_name(out, cur) + 8
        rdlen = struct.unpack("!H", out[cur : cur + 2])[0]
        cur += 2 + rdlen
    for _ in range(ar):
        if cur >= len(out):
            break
        cur = skip_dns_name(out, cur)
        if cur + 10 > len(out):
            break
        rrtype, rrclass = struct.unpack("!HH", out[cur : cur + 4])
        rdlen = struct.unpack("!H", out[cur + 8 : cur + 10])[0]
        if rrtype == 41 and rrclass < 1232:
            out[cur + 2 : cur + 4] = b"\x04\xd0"
        cur += 10 + rdlen
    return bytes(out)


def rewrite_qname_zone(pkt, old_zone_labels, new_zone_labels):
    # If client queried ALT_DNSTT_ZONE_LABELS, rewrite zone suffix to SG_ZONE_LABELS for dnstt-server.
    if len(pkt) < 12:
        return pkt
    labels, qend_name = parse_qname(pkt, 12)
    if len(labels) <= len(old_zone_labels) or labels[-len(old_zone_labels):] != old_zone_labels:
        return pkt
    new_labels = labels[:-len(old_zone_labels)] + new_zone_labels
    new_qname = bytearray()
    for lbl in new_labels:
        new_qname.append(len(lbl))
        new_qname.extend(lbl)
    new_qname.append(0)
    return pkt[:12] + bytes(new_qname) + pkt[qend_name:]


def build_nodata_or_apex(orig_tx, orig_flags, orig_qsec, qtype, is_ns_host=False):
    echo_bits = orig_flags & 0x0110
    flags = 0x8400 | echo_bits
    if is_ns_host:
        if qtype == 1:
            hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1, 0, 1)
            ans = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 300, 4) + VPS_IP_BYTES
            return hdr + orig_qsec + ans + OPT_WIRE
        hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 0, 1, 1)
        soa_rdata = NS_WIRE + HOSTMASTER_WIRE + struct.pack("!IIIII", 1, 3600, 600, 86400, 5)
        soa_rr = b"\xc0\x0c" + struct.pack("!HHIH", 6, 1, 5, len(soa_rdata)) + soa_rdata
        return hdr + orig_qsec + soa_rr + OPT_WIRE

    if qtype == 2:  # NS
        hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1, 0, 2)
        ans = b"\xc0\x0c" + struct.pack("!HHIH", 2, 1, 300, len(NS_WIRE)) + NS_WIRE
        add_a = NS_WIRE + struct.pack("!HHIH", 1, 1, 300, 4) + VPS_IP_BYTES
        return hdr + orig_qsec + ans + add_a + OPT_WIRE
    soa_rdata = NS_WIRE + HOSTMASTER_WIRE + struct.pack("!IIIII", 1, 3600, 600, 86400, 5)
    hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1 if qtype == 6 else 0, 0 if qtype == 6 else 1, 1)
    soa_rr = b"\xc0\x0c" + struct.pack("!HHIH", 6, 1, 5, len(soa_rdata)) + soa_rdata
    return hdr + orig_qsec + soa_rr + OPT_WIRE


def extract_client_id(labels, zone_len):
    if len(labels) <= zone_len:
        return None
    sub = b"".join(labels[:-zone_len]).decode("ascii", "ignore").lower()
    if len(sub) < 13:
        return None
    b32 = sub[:16]
    pad = (-len(b32)) % 8
    try:
        raw = base64.b32decode((b32 + "=" * pad).upper())
        return raw[:8] if len(raw) >= 8 else None
    except Exception:
        return None


def parse_txt_payload(resp):
    if len(resp) < 12:
        return 0, b""
    flags = struct.unpack("!H", resp[2:4])[0]
    rcode = flags & 0x0F
    qd, an = struct.unpack("!HH", resp[4:8])
    p = 12
    for _ in range(qd):
        p = skip_dns_name(resp, p) + 4
    out = bytearray()
    for _ in range(an):
        if p >= len(resp):
            break
        p = skip_dns_name(resp, p)
        if p + 10 > len(resp):
            break
        rrtype, _, _, rdlen = struct.unpack("!HHIH", resp[p : p + 10])
        p += 10
        rd_end = min(p + rdlen, len(resp))
        if rrtype == 16:
            q = p
            while q < rd_end:
                slen = resp[q]
                q += 1
                cp = min(slen, rd_end - q)
                if cp > 0:
                    out.extend(resp[q : q + cp])
                    q += cp
        p = rd_end
    return rcode, bytes(out)


def split_framed_packets(payload):
    if not payload:
        return []
    frames = []
    i = 0
    n = len(payload)
    while i + 2 <= n:
        flen = (payload[i] << 8) | payload[i + 1]
        if flen <= 0 or i + 2 + flen > n:
            break
        frames.append(payload[i : i + 2 + flen])
        i += 2 + flen
    if not frames and payload:
        frames.append(payload)
    return frames


STREAM_WRAP_QTYPES = (10, 16, 32, 40, 48, 61, 64, 65, 65280)
BX_SINK_PREFIX = b"\x41\x03Content-Type: application/octet-stream\r\n\r\n"


def max_reply_payload_for(orig_qsec, wrap_qtype):
    if wrap_qtype == 40:
        return max(900, min(1086, 1228 - 12 - len(orig_qsec) - 68))
    if wrap_qtype in (10, 32, 61, 65280):
        return max(940, min(1130, 1228 - 12 - len(orig_qsec) - 24))
    if wrap_qtype in (64, 65):
        return max(940, min(1130, 1228 - 12 - len(orig_qsec) - 34))
    if wrap_qtype == 48:
        return max(940, min(1100, 1228 - 12 - len(orig_qsec) - 48))
    return max(940, min(1120, 1224 - 12 - len(orig_qsec) - 32))


def drain_stream_payload(q, max_bytes):
    out = bytearray()
    while q:
        nxt = q[0]
        if out and len(out) + len(nxt) > max_bytes:
            break
        out.extend(q.popleft())
    return bytes(out)


def build_svcb_reply(orig_tx, orig_flags, orig_qsec, qtype, payload):
    val = b"\x01" + payload
    rdata = b"\x00\x01\x00" + struct.pack("!HH", 0xFF00, len(val)) + val
    flags = 0x8400 | (orig_flags & 0x0110)
    hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1, 0, 1)
    ans = b"\xc0\x0c" + struct.pack("!HHIH", qtype, 1, 0, len(rdata)) + rdata
    return hdr + orig_qsec + ans + OPT_WIRE


def build_dnskey_reply(orig_tx, orig_flags, orig_qsec, payload):
    rdata = b"\x00\x00\x03\xfd" + DNSKEY_PREFIX_WIRE + payload
    flags = 0x8400 | (orig_flags & 0x0110)
    hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1, 0, 1)
    ans = b"\xc0\x0c" + struct.pack("!HHIH", 48, 1, 0, len(rdata)) + rdata
    return hdr + orig_qsec + ans + OPT_WIRE


def build_txt_reply(orig_tx, orig_flags, orig_qsec, payload):
    flags = 0x8400 | (orig_flags & 0x0110)
    if not payload:
        hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 0, 0, 1)
        return hdr + orig_qsec + OPT_WIRE
    rdata = bytearray()
    for i in range(0, len(payload), 255):
        part = payload[i : i + 255]
        rdata.append(len(part))
        rdata.extend(part)
    hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1, 0, 1)
    ans = b"\xc0\x0c" + struct.pack("!HHIH", 16, 1, 0, len(rdata)) + bytes(rdata)
    return hdr + orig_qsec + ans + OPT_WIRE


def build_raw_reply(orig_tx, orig_flags, orig_qsec, qtype, payload):
    flags = 0x8400 | (orig_flags & 0x0110)
    hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1, 0, 1)
    ans = b"\xc0\x0c" + struct.pack("!HHIH", qtype, 1, 0, len(payload)) + payload
    return hdr + orig_qsec + ans + OPT_WIRE


def build_bx_reply(orig_tx, orig_flags, orig_qsec, payload):
    rdata = BX_SINK_PREFIX + payload
    flags = 0x8400 | (orig_flags & 0x0110)
    hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 1, 0, 1)
    ans = b"\xc0\x0c" + struct.pack("!HHIH", 40, 1, 0, len(rdata)) + rdata
    return hdr + orig_qsec + ans + OPT_WIRE


def send_stream_reply(ext_sock, client_addr, orig_tx, orig_flags, orig_qsec, wrap_qtype, payload):
    if wrap_qtype == 40:
        safe_sendto(ext_sock, build_bx_reply(orig_tx, orig_flags, orig_qsec, payload), client_addr)
    elif wrap_qtype in (10, 32, 61, 65280):
        safe_sendto(ext_sock, build_raw_reply(orig_tx, orig_flags, orig_qsec, wrap_qtype, payload), client_addr)
    elif wrap_qtype in (64, 65):
        safe_sendto(ext_sock, build_svcb_reply(orig_tx, orig_flags, orig_qsec, wrap_qtype, payload), client_addr)
    elif wrap_qtype == 48:
        safe_sendto(ext_sock, build_dnskey_reply(orig_tx, orig_flags, orig_qsec, payload), client_addr)
    elif wrap_qtype == 16:
        safe_sendto(ext_sock, build_txt_reply(orig_tx, orig_flags, orig_qsec, payload), client_addr)


def flush_waiting_for_key(ext_sock, dnstt_pending, pending_by_key, stream_queue, key):
    sq = stream_queue.get(key)
    if not sq:
        return
    pq = pending_by_key.get(key)
    if not pq:
        return
    while sq and pq:
        b_tx = pq.popleft()
        info = dnstt_pending.get(b_tx)
        if info is None or info[7]:
            continue
        wrap_qtype = info[4]
        if wrap_qtype not in STREAM_WRAP_QTYPES:
            continue
        to_send = drain_stream_payload(sq, max_reply_payload_for(info[3], wrap_qtype))
        if to_send:
            send_stream_reply(ext_sock, info[0], info[1], info[2], info[3], wrap_qtype, to_send)
            info[7] = True


def process_dnstt_responses(
    src_sock,
    ext_sock,
    dnstt_pending,
    pending_by_key,
    last_seen,
    stream_queue,
    msg_seq,
    down_queue,
    now,
):
    while True:
        try:
            resp, _ = src_sock.recvfrom(4096)
        except BlockingIOError:
            break
        if len(resp) < 12:
            continue
        b_tx = struct.unpack("!H", resp[0:2])[0]
        info = dnstt_pending.pop(b_tx, None)
        if info is None:
            continue
        client_addr, orig_tx, orig_flags, orig_qsec, wrap_qtype, key, _, replied = info

        if wrap_qtype == 0:
            if not replied:
                safe_sendto(ext_sock, orig_tx + resp[2:], client_addr)
            continue

        try:
            rcode, payload = parse_txt_payload(resp)
        except Exception:
            continue

        if rcode != 0:
            if not replied:
                flags = struct.unpack("!H", resp[2:4])[0]
                hdr = orig_tx + struct.pack("!HHHHH", flags, 1, 0, 0, 1)
                safe_sendto(ext_sock, hdr + orig_qsec + OPT_WIRE, client_addr)
            continue

        if wrap_qtype in STREAM_WRAP_QTYPES:
            last_seen[key] = now
            sq = stream_queue[key]
            if payload:
                for fr in split_framed_packets(payload):
                    if len(sq) < STREAM_QUEUE_MAX:
                        sq.append(fr)
            if not replied:
                to_send = drain_stream_payload(sq, max_reply_payload_for(orig_qsec, wrap_qtype))
                send_stream_reply(ext_sock, client_addr, orig_tx, orig_flags, orig_qsec, wrap_qtype, to_send)
            if sq:
                flush_waiting_for_key(ext_sock, dnstt_pending, pending_by_key, stream_queue, key)
            continue

        last_seen[key] = now
        if payload:
            seq = (msg_seq[key] % 255) + 1
            msg_seq[key] = seq
            chunks = [payload[i : i + CHUNK_SIZE] for i in range(0, len(payload), CHUNK_SIZE)]
            total = len(chunks)
            q = down_queue[key]
            for idx, ch in enumerate(chunks):
                rr = bytes([seq, idx, total, len(ch)]) + ch.ljust(CHUNK_SIZE, b"\x00")
                q.append(rr)

        if not replied:
            q = down_queue[key]
            rrs = []
            max_rrs = max(1, min(MAX_RRS_PER_PKT, (496 - 23 - len(orig_qsec)) // 28))
            while q and len(rrs) < max_rrs:
                rrs.append(q.popleft())
            if not rrs:
                rrs = [b"\x00" * 16]

            hdr = orig_tx + struct.pack("!HHHHH", 0x8400 | (orig_flags & 0x0110), 1, len(rrs), 0, 1)
            ans = bytearray()
            for ip6 in rrs:
                ans.extend(b"\xc0\x0c")
                ans.extend(struct.pack("!HHIH", 28, 1, 0, 16))
                ans.extend(ip6)
            safe_sendto(ext_sock, hdr + orig_qsec + bytes(ans) + OPT_WIRE, client_addr)


def main():
    ext_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ext_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ext_sock.bind(LISTEN_ADDR)
    ext_sock.setblocking(False)

    dnstt_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dnstt_sock.setblocking(False)

    zivpn_dnstt_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    zivpn_dnstt_sock.setblocking(False)

    hc_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    hc_sock.setblocking(False)

    for s in (ext_sock, dnstt_sock, zivpn_dnstt_sock, hc_sock):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, UDP_SOCK_BUF)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, UDP_SOCK_BUF)
        except OSError:
            pass

    # dnstt_pending[b_tx] = [client_addr, orig_tx, orig_flags, orig_qsec, wrap_qtype, key, sent_time, replied]
    dnstt_pending = {}
    pending_by_key = defaultdict(deque)
    hc_pending = {}
    msg_seq = defaultdict(int)
    down_queue = defaultdict(deque)
    stream_queue = defaultdict(deque)
    last_seen = {}
    tx_dnstt = 1
    tx_hc = 1
    last_gc = time.monotonic()

    while True:
        rlist, _, _ = select.select([ext_sock, dnstt_sock, zivpn_dnstt_sock, hc_sock], [], [], 0.002)
        now = time.monotonic()

        if ext_sock in rlist:
            while True:
                try:
                    data, client_addr = ext_sock.recvfrom(4096)
                except BlockingIOError:
                    break
                if len(data) < 12:
                    continue
                try:
                    orig_flags, qd = struct.unpack("!HH", data[2:6])
                    if qd < 1:
                        continue
                    labels, qend_name = parse_qname(data, 12)
                    if qend_name + 4 > len(data):
                        continue
                    qtype, _ = struct.unpack("!HH", data[qend_name : qend_name + 4])
                    qsec = data[12 : qend_name + 4]
                except Exception:
                    continue

                if labels == NS_LABELS:
                    safe_sendto(ext_sock, build_nodata_or_apex(data[0:2], orig_flags, qsec, qtype, is_ns_host=True), client_addr)
                    continue

                if labels in (SG_ZONE_LABELS, ALT_DNSTT_ZONE_LABELS) or (
                    len(labels) <= len(SG_ZONE_LABELS) and qtype in (2, 6, 43, 48)
                ):
                    safe_sendto(ext_sock, build_nodata_or_apex(data[0:2], orig_flags, qsec, qtype), client_addr)
                    continue

                is_sg_sub = len(labels) > len(SG_ZONE_LABELS) and labels[-len(SG_ZONE_LABELS):] == SG_ZONE_LABELS
                is_alt_sub = len(labels) > len(ALT_DNSTT_ZONE_LABELS) and labels[-len(ALT_DNSTT_ZONE_LABELS):] == ALT_DNSTT_ZONE_LABELS

                cid = None
                route_dnstt = False
                route_zivpn = False
                if is_alt_sub:
                    cid = extract_client_id(labels, len(ALT_DNSTT_ZONE_LABELS))
                    route_dnstt = True
                elif is_sg_sub:
                    cid = extract_client_id(labels, len(SG_ZONE_LABELS))
                    if cid is not None and cid[:3] == ZIVPN_MAGIC:
                        route_dnstt = True
                        route_zivpn = True
                    elif cid is not None and cid[:3] == DNSTT_MAGIC:
                        route_dnstt = True

                if route_dnstt and qtype in (10, 16, 28, 32, 40, 48, 61, 64, 65, 65280):
                    tx_dnstt = (tx_dnstt + 1) & 0xFFFF or 1
                    b_tx = struct.pack("!H", tx_dnstt)
                    key = cid or client_addr[0].encode()
                    last_seen[key] = now
                    pkt = rewrite_qname_zone(data, ALT_DNSTT_ZONE_LABELS, SG_ZONE_LABELS) if is_alt_sub else data
                    rewritten = bytearray(ensure_edns_1232(pkt))
                    rewritten[0:2] = b_tx
                    if is_alt_sub:
                        _, rqend = parse_qname(rewritten, 12)
                    else:
                        rqend = qend_name
                    if qtype in STREAM_WRAP_QTYPES:
                        rewritten[rqend : rqend + 2] = b"\x00\x10"
                        sq = stream_queue.get(key)
                        if sq:
                            to_send = drain_stream_payload(sq, max_reply_payload_for(qsec, qtype))
                            send_stream_reply(ext_sock, client_addr, data[0:2], orig_flags, qsec, qtype, to_send)
                            dnstt_pending[tx_dnstt] = [client_addr, data[0:2], orig_flags, qsec, qtype, key, now, True]
                        else:
                            dnstt_pending[tx_dnstt] = [client_addr, data[0:2], orig_flags, qsec, qtype, key, now, False]
                            pending_by_key[key].append(tx_dnstt)
                    elif qtype == 28:
                        rewritten[rqend : rqend + 2] = b"\x00\x10"
                        dnstt_pending[tx_dnstt] = [client_addr, data[0:2], orig_flags, qsec, 28, key, now, False]
                    else:
                        dnstt_pending[tx_dnstt] = [client_addr, data[0:2], orig_flags, qsec, 0, None, now, False]
                    if route_zivpn:
                        safe_sendto(zivpn_dnstt_sock, bytes(rewritten), ZIVPN_DNSTT_ADDR)
                    else:
                        safe_sendto(dnstt_sock, bytes(rewritten), DNSTT_ADDR)
                    continue

                # Default: transparent proxy to HTTP Custom slowdns (127.0.0.1:5354)
                tx_hc = (tx_hc + 1) & 0xFFFF or 1
                hc_pending[tx_hc] = [client_addr, data[0:2], now]
                fwd = struct.pack("!H", tx_hc) + data[2:]
                safe_sendto(hc_sock, fwd, HC_ADDR)

        if hc_sock in rlist:
            while True:
                try:
                    resp, _ = hc_sock.recvfrom(4096)
                except BlockingIOError:
                    break
                if len(resp) < 12:
                    continue
                b_tx = struct.unpack("!H", resp[0:2])[0]
                info = hc_pending.pop(b_tx, None)
                if info is not None:
                    safe_sendto(ext_sock, info[1] + resp[2:], info[0])

        if dnstt_sock in rlist:
            process_dnstt_responses(
                dnstt_sock, ext_sock, dnstt_pending, pending_by_key, last_seen, stream_queue, msg_seq, down_queue, now
            )

        if zivpn_dnstt_sock in rlist:
            process_dnstt_responses(
                zivpn_dnstt_sock, ext_sock, dnstt_pending, pending_by_key, last_seen, stream_queue, msg_seq, down_queue, now
            )

        # Fast-reply empty/queued stream polls before XL's UDP retry
        for b_tx, info in dnstt_pending.items():
            if info[7]:
                continue
            wrap_qtype = info[4]
            if wrap_qtype not in STREAM_WRAP_QTYPES:
                continue
            key = info[5]
            sq = stream_queue.get(key)
            hold_limit = HOLD_QUEUED_SEC if sq else HOLD_EMPTY_SEC
            if now - info[6] >= hold_limit:
                to_send = drain_stream_payload(sq, max_reply_payload_for(info[3], wrap_qtype)) if sq else b""
                send_stream_reply(ext_sock, info[0], info[1], info[2], info[3], wrap_qtype, to_send)
                info[7] = True

        if now - last_gc > 1.0:
            last_gc = now
            expired_d = [k for k, v in dnstt_pending.items() if now - v[6] > PENDING_TTL]
            for k in expired_d:
                dnstt_pending.pop(k, None)
            expired_h = [k for k, v in hc_pending.items() if now - v[2] > PENDING_TTL]
            for k in expired_h:
                hc_pending.pop(k, None)
            for key, pq in list(pending_by_key.items()):
                while pq and (pq[0] not in dnstt_pending or dnstt_pending[pq[0]][7]):
                    pq.popleft()
                if not pq and key not in last_seen:
                    pending_by_key.pop(key, None)
            stale_cids = [k for k, ts in last_seen.items() if now - ts > 120.0]
            for k in stale_cids:
                last_seen.pop(k, None)
                down_queue.pop(k, None)
                stream_queue.pop(k, None)
                pending_by_key.pop(k, None)
                msg_seq.pop(k, None)


if __name__ == "__main__":
    main()
