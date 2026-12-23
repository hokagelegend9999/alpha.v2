#!/bin/bash
# =====================================================================
#  HOKAGE LEGEND - SLOWDNS TURBO INSTALLER (DUAL-MODE + RAM GUARD)
#  - RAM <  1 GB (< 900 MB)      : Skip SlowDNS installation
#  - RAM ~  1 GB (900-1749 MB)   : Install dnstt-server Turbo (MTU 1232,
#                                  KCP wnd=512, NoDelay(1,10,2,1)) + demux
#  - RAM >= 2 GB (>= 1750 MB)    : Install Dual-Mode dnstt Turbo + HTTP Custom
#                                  (slowdns HC + dnstt Turbo + demux + Turbo bridge)
# =====================================================================

Green="\e[92;1m"
RED="\033[31m"
YELLOW="\033[33m"
CYAN="\033[36m"
NC='\e[0m'

if [ "${EUID}" -ne 0 ]; then
    echo -e "${RED}Error: Installer ini harus dijalankan sebagai root!${NC}"
    exit 1
fi

if curl -fsSL --max-time 4 "https://id.hokagelegend.net/alpha.v2/slowdns/slowdns.sh" >/dev/null 2>&1; then
    REPO_RAW="${REPO_RAW:-https://id.hokagelegend.net/alpha.v2/slowdns}"
elif curl -fsSL --max-time 4 "http://103.93.160.162:8081/alpha.v2/slowdns/slowdns.sh" >/dev/null 2>&1; then
    REPO_RAW="${REPO_RAW:-http://103.93.160.162:8081/alpha.v2/slowdns}"
else
    REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/hokagelegend9999/alpha.v2/main/slowdns}"
fi
RAM_MB=$(awk '/^MemTotal:/ {printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo 0)

echo -e "${CYAN}======================================================${NC}"
echo -e "${Green}  SLOWDNS TURBO INSTALLER (SMART RAM: ${RAM_MB} MB)   ${NC}"
echo -e "${CYAN}======================================================${NC}"

# --- RULE 1: DI BAWAH RAM 1 GB -> JANGAN DI-INSTALL ---
if [ "$RAM_MB" -lt 900 ]; then
    echo -e "${YELLOW}[!] RAM Terdeteksi: ${RAM_MB} MB (Di bawah 1 GB).${NC}"
    echo -e "${YELLOW}[!] Sesuai kebijakan sistem, SlowDNS & HTTP Custom TIDAK diinstall agar VPS tidak kehabisan memori.${NC}"
    systemctl stop slowdns dnstt dnstt-xl-bridge slowdns-demux dnstt-zivpn zivpn-dnstt-bridge server-sldns client-sldns 2>/dev/null || true
    systemctl disable slowdns dnstt dnstt-xl-bridge slowdns-demux dnstt-zivpn zivpn-dnstt-bridge server-sldns client-sldns 2>/dev/null || true
    exit 0
fi

# --- DETEKSI DOMAIN, NS DOMAIN, & IP ---
PUBLIC_IP=$(curl -sS --max-time 5 ipv4.icanhazip.com 2>/dev/null || curl -sS --max-time 5 icanhazip.com 2>/dev/null || hostname -I | awk '{print $1}')
LOCAL_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')
[[ -z "$LOCAL_IP" ]] && LOCAL_IP=$(hostname -I | awk '{print $1}')
PRIMARY_IFACE=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev") {print $(i+1); exit}}')

domain=$(cat /etc/xray/domain 2>/dev/null || true)
if [[ -z "$domain" && -n "$AUTO_DOMAIN" ]]; then
    domain="$AUTO_DOMAIN"
fi
if [[ -z "$domain" && -t 0 ]]; then
    read -rp "Masukkan Domain Utama VPS (contoh: sg.domain.com): " domain
fi
[[ -z "$domain" ]] && domain="$PUBLIC_IP"

if [[ -n "$AUTO_NS" ]]; then
    NS_DOMAIN=$(echo "$AUTO_NS" | tr -d '[:space:]')
elif [[ -s /etc/xray/dns ]]; then
    NS_DOMAIN=$(cat /etc/xray/dns | tr -d '[:space:]')
elif [[ -s /root/nsdomain ]]; then
    NS_DOMAIN=$(cat /root/nsdomain | tr -d '[:space:]')
elif [[ -t 0 ]]; then
    read -rp "Masukkan NS Domain SlowDNS [dns.${domain}]: " manual_ns
    NS_DOMAIN="${manual_ns:-dns.${domain}}"
else
    if [[ $(echo "$domain" | tr -cd '.' | wc -c) -ge 2 ]]; then
        NS_DOMAIN="dns-${domain%%.*}.${domain#*.}"
    else
        NS_DOMAIN="dns.${domain}"
    fi
fi

mkdir -p /etc/xray /etc/slowdns /etc/dnstt
echo "$NS_DOMAIN" > /root/nsdomain
echo "$NS_DOMAIN" > /etc/xray/dns

# --- TUNING KERNEL UDP BUFFER & OPENSSH CONCURRENCY UNTUK SLOWDNS TURBO ---
cat > /etc/sysctl.d/99-slowdns-turbo.conf <<'SYSCTL'
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.core.rmem_default = 2097152
net.core.wmem_default = 2097152
net.core.netdev_max_backlog = 16384
SYSCTL
sysctl --system >/dev/null 2>&1 || true

if [ -f /etc/ssh/sshd_config ]; then
    cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.bak.slowdns-turbo 2>/dev/null || true
    grep -qE '^[[:space:]]*AllowTcpForwarding[[:space:]]+' /etc/ssh/sshd_config || echo 'AllowTcpForwarding yes' >> /etc/ssh/sshd_config
    if grep -qE '^[[:space:]]*MaxStartups[[:space:]]+' /etc/ssh/sshd_config; then
        sed -i 's/^[[:space:]]*MaxStartups[[:space:]].*/MaxStartups 50:30:200/' /etc/ssh/sshd_config
    else
        echo 'MaxStartups 50:30:200' >> /etc/ssh/sshd_config
    fi
    if grep -qE '^[[:space:]]*MaxSessions[[:space:]]+' /etc/ssh/sshd_config; then
        sed -i 's/^[[:space:]]*MaxSessions[[:space:]].*/MaxSessions 32/' /etc/ssh/sshd_config
    else
        echo 'MaxSessions 32' >> /etc/ssh/sshd_config
    fi
    if sshd -t 2>/dev/null; then
        systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
    else
        cp -a /etc/ssh/sshd_config.bak.slowdns-turbo /etc/ssh/sshd_config 2>/dev/null || true
    fi
fi

# --- INSTALL HEV-SOCKS5-SERVER (LOOPBACK 127.0.0.1:10800 UNTUK SLOWDNS SOCKS5) ---
install_hev_socks5() {
    local bin_dst="/usr/local/bin/hev-socks5-server"
    if [ ! -x "$bin_dst" ] || ! "$bin_dst" --version >/dev/null 2>&1; then
        echo "[*] Memasang hev-socks5-server (Loopback 127.0.0.1:10800)..."
        wget -q -O "${bin_dst}.tmp" "${REPO_RAW}/hev-socks5-server" 2>/dev/null || true
        if [ -s "${bin_dst}.tmp" ]; then
            chmod 0755 "${bin_dst}.tmp"
            if "${bin_dst}.tmp" --version >/dev/null 2>&1; then
                mv -f "${bin_dst}.tmp" "$bin_dst"
            else
                rm -f "${bin_dst}.tmp"
            fi
        else
            rm -f "${bin_dst}.tmp"
        fi
    fi

    if [ ! -x "$bin_dst" ] || ! "$bin_dst" --version >/dev/null 2>&1; then
        echo "[*] Mengompilasi hev-socks5-server dari source..."
        apt-get update -qq >/dev/null 2>&1 || true
        apt-get install -y -qq git build-essential gcc make >/dev/null 2>&1 || true
        rm -rf /tmp/hev-socks5-server
        if git clone --depth 1 --recursive https://github.com/heiher/hev-socks5-server.git /tmp/hev-socks5-server >/dev/null 2>&1; then
            if make -C /tmp/hev-socks5-server -j"$(nproc)" >/dev/null 2>&1 && [ -x /tmp/hev-socks5-server/bin/hev-socks5-server ]; then
                install -m 0755 /tmp/hev-socks5-server/bin/hev-socks5-server "$bin_dst"
            fi
        fi
        rm -rf /tmp/hev-socks5-server
    fi

    if [ -x "$bin_dst" ]; then
        cat > /etc/hev-socks5-server.yml << 'HEVCFG'
main:
  workers: 4
  port: 10800
  listen-address: '127.0.0.1'
  udp-port: 0
  udp-listen-address: '127.0.0.1'
  listen-ipv6-only: false
  domain-address-type: ipv4
  mark: 0

misc:
  task-stack-size: 38192
  udp-recv-buffer-size: 524288
  udp-copy-buffer-nums: 10
  connect-timeout: 10000
  tcp-read-write-timeout: 300000
  udp-new-timeout: 10000
  udp-read-write-timeout: 60000
  log-file: stderr
  log-level: warn
  limit-nofile: 65535
HEVCFG

        cat > /etc/systemd/system/hev-socks5.service << 'HEVUNIT'
[Unit]
Description=hev-socks5-server (Loopback SOCKS5 TCP+UDP Helper for SlowDNS/SSH)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/hev-socks5-server /etc/hev-socks5-server.yml
Restart=always
RestartSec=2
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
HEVUNIT
        systemctl daemon-reload
        systemctl enable hev-socks5 >/dev/null 2>&1 || true
        systemctl restart hev-socks5 >/dev/null 2>&1 || true
    fi
}
install_hev_socks5

install_zivpn_dnstt_bridge() {
    wget -q -O /usr/local/bin/zivpn-dnstt-bridge.py "${REPO_RAW}/zivpn-dnstt-bridge.py" 2>/dev/null || true
    if [ -s /usr/local/bin/zivpn-dnstt-bridge.py ]; then
        chmod 0755 /usr/local/bin/zivpn-dnstt-bridge.py
        cat > /etc/systemd/system/zivpn-dnstt-bridge.service <<'ZVUNIT'
[Unit]
Description=ZIVPN TCP-to-UDP Bridge for dnstt
After=network.target zivpn.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 -u /usr/local/bin/zivpn-dnstt-bridge.py
Restart=always
RestartSec=2
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
ZVUNIT

        cat > /etc/systemd/system/dnstt-zivpn.service <<ZVDTUNIT
[Unit]
Description=dnstt SlowDNS server for ZIVPN (Loopback 5355)
After=network.target zivpn-dnstt-bridge.service

[Service]
Type=simple
ExecStart=/usr/local/bin/dnstt-server -udp 127.0.0.1:5355 -mtu 1180 -privkey-file /etc/dnstt/server.key ${NS_DOMAIN} 127.0.0.1:5359
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
ZVDTUNIT
        systemctl daemon-reload
        systemctl enable zivpn-dnstt-bridge dnstt-zivpn >/dev/null 2>&1 || true
        systemctl restart zivpn-dnstt-bridge dnstt-zivpn >/dev/null 2>&1 || true
    fi
}

# --- BERSIHKAN KONFIGURASI LAMA & PORT 5300 REDIRECT ---
systemctl stop slowdns dnstt dnstt-xl-bridge slowdns-demux dnstt-zivpn zivpn-dnstt-bridge server-sldns client-sldns 2>/dev/null || true
systemctl disable server-sldns client-sldns 2>/dev/null || true
rm -f /etc/systemd/system/server-sldns.service /etc/systemd/system/client-sldns.service
iptables -t nat -D PREROUTING -p udp --dport 53 -j REDIRECT --to-ports 5300 2>/dev/null || true
iptables -D INPUT -p udp --dport 5300 -j ACCEPT 2>/dev/null || true
if [ -f /etc/rc.local ]; then
    sed -i '/--dport 5300/d;/--to-ports 5300/d' /etc/rc.local 2>/dev/null || true
fi
for _ipt_f in /etc/iptables/rules.v4 /etc/iptables.up.rules; do
    [ -f "$_ipt_f" ] && sed -i '/--to-ports 5300/d;/--dport 5300/d' "$_ipt_f" 2>/dev/null || true
done

# Pastikan port 53 UDP terbuka
iptables -C INPUT -p udp --dport 53 -j ACCEPT 2>/dev/null || iptables -I INPUT -p udp --dport 53 -j ACCEPT 2>/dev/null || true
netfilter-persistent save >/dev/null 2>&1 || true

# Download dnstt-server Turbo (KCP wnd=512/512, NoDelay(1,10,2,1), 4 sendLoop, smux 4MB/8MB, 4MB UDP buf)
echo "[*] Mengunduh dnstt-server Turbo..."
wget -q -O /usr/local/bin/dnstt-server "${REPO_RAW}/dnstt-server"
chmod +x /usr/local/bin/dnstt-server

if [[ ! -s /etc/dnstt/server.key || ! -s /etc/dnstt/server.pub ]]; then
    /usr/local/bin/dnstt-server -gen-key -privkey-file /etc/dnstt/server.key -pubkey-file /etc/dnstt/server.pub
    chmod 600 /etc/dnstt/server.key
    chmod 644 /etc/dnstt/server.pub
fi

# --- RULE 2: RAM 1 GB (900 - 1749 MB) -> INSTALL DNSTT TURBO SAJA TANPA HTTP CUSTOM DUAL-MODE ---
if [ "$RAM_MB" -lt 1750 ]; then
    echo -e "${YELLOW}[*] RAM ${RAM_MB} MB (1 GB Class): Menginstall SlowDNS Turbo (dnstt MTU 1232 UDP 53). HTTP Custom Dual-Mode dilewati.${NC}"
    systemctl disable slowdns dnstt-xl-bridge 2>/dev/null || true
    rm -f /etc/systemd/system/dnstt-xl-bridge.service

    # Bebaskan port 53 jika hanya pakai dnstt-server langsung di :53
    if systemctl is-active --quiet systemd-resolved; then
        systemctl stop systemd-resolved 2>/dev/null || true
        systemctl disable systemd-resolved 2>/dev/null || true
        chattr -i /etc/resolv.conf 2>/dev/null || true
        printf "nameserver 8.8.8.8\nnameserver 1.1.1.1\n" > /etc/resolv.conf
    fi

    wget -q -O /usr/local/bin/slowdns-demux.py "${REPO_RAW}/slowdns-demux.py"
    chmod 0755 /usr/local/bin/slowdns-demux.py
    cat > /etc/systemd/system/slowdns-demux.service <<'UNIT'
[Unit]
Description=SlowDNS Protocol Demultiplexer (SSH / HTTP-WS / TLS-WS / gRPC / SOCKS5)
After=network-online.target haproxy.service nginx.service xray.service hev-socks5.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -u /usr/local/bin/slowdns-demux.py
Restart=always
RestartSec=1
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT

    cat > /etc/systemd/system/dnstt.service <<UNIT
[Unit]
Description=dnstt SlowDNS Server Turbo (1GB Dual-Protocol SSH + Xray Mode)
After=network.target slowdns-demux.service

[Service]
Type=simple
ExecStart=/usr/local/bin/dnstt-server -udp 0.0.0.0:53 -mtu 1232 -privkey-file /etc/dnstt/server.key ${NS_DOMAIN} 127.0.0.1:5358
Restart=always
RestartSec=2
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT

    cp -f /etc/dnstt/server.pub /etc/slowdns/server.pub
    cp -f /etc/dnstt/server.pub /root/server.pub
    systemctl daemon-reload
    systemctl enable dnstt slowdns-demux
    systemctl restart slowdns-demux dnstt

    PUB_KEY=$(cat /etc/slowdns/server.pub)
    echo -e "${Green}[OK] SlowDNS Turbo (dnstt MTU 1232) berhasil diinstall!${NC}"
    echo -e " NS Domain  : ${Green}${NS_DOMAIN}${NC}"
    echo -e " Public Key : ${Green}${PUB_KEY}${NC}"
    echo -e " Mode       : ${YELLOW}dnstt Turbo (:53 MTU 1232 -> 127.0.0.1:5358 OpenSSH/Xray)${NC}"
    exit 0
fi

# --- RULE 3: RAM >= 2 GB (>= 1750 MB) -> FULL TENCENT DUAL-MODE TURBO (DNSTT TURBO + HTTP CUSTOM + DEMUX + TURBO BRIDGE) ---
echo -e "${Green}[*] RAM ${RAM_MB} MB (>= 2 GB): Menginstall SlowDNS Dual-Mode Turbo (dnstt Turbo MTU 1232 + HTTP Custom)...${NC}"

# 1. Pasang /root/slowdns (HTTP Custom Khusus HC)
mkdir -p /root/slowdns
wget -q -O /root/slowdns/slowdns "${REPO_RAW}/slowdns"
wget -q -O /root/slowdns/install.sh "${REPO_RAW}/install.sh"
wget -q -O /usr/local/bin/slowdns-demux.py "${REPO_RAW}/slowdns-demux.py"
wget -q -O /usr/local/bin/dnstt-xl-bridge.py "${REPO_RAW}/dnstt-xl-bridge.py"
chmod 0755 /root/slowdns/slowdns /root/slowdns/install.sh /usr/local/bin/slowdns-demux.py /usr/local/bin/dnstt-xl-bridge.py

if [[ ! -s /root/slowdns/server.key || ! -s /root/slowdns/server.pub ]]; then
    /root/slowdns/slowdns -gen-key -privkey-file /root/slowdns/server.key -pubkey-file /root/slowdns/server.pub
fi
chmod 0600 /root/slowdns/server.key
chmod 0644 /root/slowdns/server.pub
# Samakan keypair dnstt dengan SlowDNS HTTP Custom agar 1 Public Key berlaku untuk HC & Hokage VPN
cp -f /root/slowdns/server.key /etc/dnstt/server.key
cp -f /root/slowdns/server.pub /etc/dnstt/server.pub
chmod 0600 /etc/dnstt/server.key
chmod 0644 /etc/dnstt/server.pub
ln -sf /root/slowdns/server.pub /etc/slowdns/server.pub
cp -f /root/slowdns/server.pub /root/server.pub

cat > /root/slowdns/slowdns.env <<ENVF
SLOWDNS_BINARY="slowdns"
SLOWDNS_UDP_ADDR="127.0.0.1:5354"
SLOWDNS_PRIVKEY_FILE="/root/slowdns/server.key"
SLOWDNS_DOMAIN="${NS_DOMAIN}"
SLOWDNS_UPSTREAM_ADDR="127.0.0.1:5358"
SLOWDNS_EXTRA_ARGS=""
SLOWDNS_DIRECT_IPV4=""
SLOWDNS_DIRECT_INTERFACE=""
SLOWDNS_DIRECT_BINDINGS=""
ENVF
chmod 0600 /root/slowdns/slowdns.env

cat > /etc/systemd/system/slowdns.service <<'UNIT'
[Unit]
Description=SlowDNS server (HTTP Custom Khusus HC)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/root/slowdns
EnvironmentFile=/root/slowdns/slowdns.env
ExecStart=/root/slowdns/slowdns -udp ${SLOWDNS_UDP_ADDR} -privkey-file ${SLOWDNS_PRIVKEY_FILE} $SLOWDNS_EXTRA_ARGS ${SLOWDNS_DOMAIN} ${SLOWDNS_UPSTREAM_ADDR}
Restart=on-failure
RestartSec=5s
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT

mkdir -p /etc/systemd/system/slowdns.service.d
cat > /etc/systemd/system/slowdns.service.d/dual-mode.conf <<'CONF'
[Service]
ExecStartPre=
ExecStopPost=
CONF

# 2. Pasang dnstt Turbo backend (127.0.0.1:5353 -mtu 1232 -> slowdns-demux 127.0.0.1:5358 -> OpenSSH :22 / Xray)
cat > /etc/systemd/system/dnstt.service <<UNIT
[Unit]
Description=dnstt SlowDNS server (Dual Mode Turbo Backend)
After=network.target slowdns-demux.service

[Service]
Type=simple
ExecStart=/usr/local/bin/dnstt-server -udp 127.0.0.1:5353 -mtu 1232 -privkey-file /etc/dnstt/server.key ${NS_DOMAIN} 127.0.0.1:5358
Restart=always
RestartSec=2
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT

# 3. Pasang slowdns-demux (127.0.0.1:5358 -> OpenSSH :22 / HTTP-WS / TLS-WS / gRPC)
cat > /etc/systemd/system/slowdns-demux.service <<'UNIT'
[Unit]
Description=SlowDNS Protocol Demultiplexer (SSH / HTTP-WS / TLS-WS / gRPC / SOCKS5)
After=network-online.target haproxy.service nginx.service xray.service hev-socks5.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -u /usr/local/bin/slowdns-demux.py
Restart=always
RestartSec=1
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT

# 4. Konfigurasi dnstt-xl-bridge Turbo (listen di <LOCAL_IP>:53 agar aman meski systemd-resolved pakai 127.0.0.53)
python3 - "$LOCAL_IP" "$PUBLIC_IP" "$NS_DOMAIN" <<'PY'
import sys, json
lip, pip, ns = sys.argv[1], sys.argv[2], sys.argv[3]
with open("/etc/slowdns/bridge.json", "w") as f:
    json.dump({"listen_ip": lip, "public_ip": pip, "ns_domain": ns}, f, indent=2)
PY

# Tambah NOTRACK UDP 53 agar throughput stabil
if [[ -n "$PRIMARY_IFACE" && -n "$LOCAL_IP" ]]; then
    iptables -t raw -C PREROUTING -d "$LOCAL_IP" -i "$PRIMARY_IFACE" -p udp --dport 53 -m comment --comment slowdns-direct -j CT --notrack 2>/dev/null || \
        iptables -t raw -I PREROUTING -d "$LOCAL_IP" -i "$PRIMARY_IFACE" -p udp --dport 53 -m comment --comment slowdns-direct -j CT --notrack 2>/dev/null || true
    iptables -t raw -C OUTPUT -s "$LOCAL_IP" -p udp --sport 53 -m comment --comment slowdns-direct -j CT --notrack 2>/dev/null || \
        iptables -t raw -I OUTPUT -s "$LOCAL_IP" -p udp --sport 53 -m comment --comment slowdns-direct -j CT --notrack 2>/dev/null || true
    netfilter-persistent save >/dev/null 2>&1 || true
fi

cat > /etc/systemd/system/dnstt-xl-bridge.service <<'UNIT'
[Unit]
Description=dnstt + HTTP Custom SlowDNS Dual-Mode Turbo Bridge
After=network.target dnstt.service slowdns.service slowdns-demux.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/dnstt-xl-bridge.py
Restart=always
RestartSec=2
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable dnstt slowdns slowdns-demux dnstt-xl-bridge
systemctl restart slowdns-demux dnstt slowdns dnstt-xl-bridge
install_zivpn_dnstt_bridge

PUB_KEY=$(cat /root/slowdns/server.pub)
echo -e "${Green}[OK] SlowDNS Dual-Mode Turbo (MTU 1232 / KCP wnd=512) Berhasil Diinstall!${NC}"
echo -e "======================================================"
echo -e " RAM Terdeteksi    : ${Green}${RAM_MB} MB (>= 2 GB)${NC}"
echo -e " NS Domain         : ${Green}${NS_DOMAIN}${NC}"
echo -e " Public Key (1 Key): ${Green}${PUB_KEY}${NC}"
echo -e " Kompatibel        : ${Green}HTTP Custom + Hokage Legend VPN (dnstt)${NC}"
echo -e " Public IP         : ${Green}${PUBLIC_IP}${NC}"
echo -e " Bridge Listen     : ${Green}${LOCAL_IP}:53 (UDP Turbo)${NC}"
echo -e "======================================================"
