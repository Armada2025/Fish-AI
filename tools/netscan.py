#!/usr/bin/env python3
"""netscan - finn enheter paa lokalnettet, vis produsent (hardware) og aapne porter.

Kun Pythons standardbibliotek. Fungerer paa Windows, Linux og macOS.

Eksempler:
  python netscan.py                      # skann eget /24-nett
  python netscan.py 192.168.5.0/24       # skann et bestemt nett
  python netscan.py --vendor dell        # vis bare Dell-enheter
  python netscan.py --host 192.168.5.200 # undersok en enkelt adresse
"""
import argparse
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

OUI_URL = "https://standards-oui.ieee.org/oui/oui.txt"
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".netscan")

PORTS = {
    21: "ftp", 22: "ssh", 23: "telnet", 25: "smtp", 53: "dns", 80: "http",
    111: "rpc", 135: "msrpc", 139: "netbios", 443: "https", 445: "smb",
    554: "rtsp", 631: "ipp", 902: "esxi", 1433: "mssql", 1883: "mqtt",
    2049: "nfs", 3000: "web", 3306: "mysql", 3389: "rdp", 5000: "web",
    5432: "postgres", 5900: "vnc", 5985: "winrm", 8000: "web",
    8006: "proxmox", 8080: "http-alt", 8123: "home-assistant",
    8291: "mikrotik", 8443: "https-alt", 9000: "web", 9090: "cockpit",
    9100: "printer", 11434: "ollama",
}

SERVER_VENDORS = ("dell", "fujitsu", "hewlett packard enterprise",
                  "super micro", "supermicro", "lenovo", "ibm")

IP_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
MAC_RE = re.compile(
    r"(?<![0-9A-Fa-f:-])([0-9A-Fa-f]{1,2}([:-])[0-9A-Fa-f]{1,2}"
    r"(?:\2[0-9A-Fa-f]{1,2}){4})(?![0-9A-Fa-f:-])")


def norm_mac(mac):
    parts = re.split(r"[:-]", mac)
    return "-".join(p.zfill(2).upper() for p in parts)


def parse_arp(text, network=None):
    """Returner {ip: mac} fra utdata av 'arp -a', 'ip neigh' eller /proc/net/arp."""
    hosts = {}
    for line in text.splitlines():
        ip_m, mac_m = IP_RE.search(line), MAC_RE.search(line)
        if not ip_m or not mac_m:
            continue
        mac = norm_mac(mac_m.group(1))
        try:
            ip = ipaddress.ip_address(ip_m.group(1))
        except ValueError:
            continue
        first = int(mac[:2], 16)
        if mac in ("FF-FF-FF-FF-FF-FF", "00-00-00-00-00-00"):
            continue
        if first & 1 or ip.is_multicast:          # kringkasting/multicast
            continue
        if network is not None:
            if ip not in network or ip == network.broadcast_address:
                continue
        hosts[str(ip)] = mac
    return hosts


def run(cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=20).stdout
        return out.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def read_arp_table():
    text = run(["arp", "-a"])
    if os.path.exists("/proc/net/arp"):
        try:
            with open("/proc/net/arp", encoding="utf-8") as fh:
                text += "\n" + fh.read()
        except OSError:
            pass
    if not MAC_RE.search(text):
        text += "\n" + run(["ip", "neigh"])
    return text


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))   # sender ingenting, velger bare grensesnitt
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def wake_arp(network, rounds=2, wait=1.5):
    """Send en liten UDP-pakke til hver adresse slik at ARP-tabellen fylles."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
    for _ in range(rounds):
        for ip in network.hosts():
            try:
                s.sendto(b"\x00", (str(ip), 9))
            except OSError:
                pass
        time.sleep(wait)
    s.close()


def load_oui(path=None):
    """Returner {'AA-BB-CC': 'Produsent'}. Lastes ned en gang, virker deretter offline."""
    path = path or os.path.join(CACHE_DIR, "oui.txt")
    if not os.path.exists(path):
        print("Laster ned produsentregisteret (en gang) ...", file=sys.stderr)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            req = urllib.request.Request(OUI_URL, headers={"User-Agent": "netscan"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            with open(path, "wb") as fh:
                fh.write(data)
        except (OSError, ValueError) as exc:
            print("  Fikk ikke lastet ned (%s). Produsent vises som ukjent.\n"
                  "  Last ned %s manuelt og bruk --oui-file." % (exc, OUI_URL),
                  file=sys.stderr)
            return {}
    table = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "(hex)" in line:
                prefix, _, name = line.partition("(hex)")
                table[prefix.strip().upper()] = name.strip()
    return table


def vendor_of(mac, oui):
    if not mac:
        return "ukjent"
    if int(mac[:2], 16) & 2:
        return "privat/tilfeldig MAC (mobil e.l.)"
    return oui.get(mac[:8], "ukjent")


def port_open(ip, port, timeout):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((ip, port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def http_info(ip, port, tls, timeout=3):
    """Hent Server-header og <title>, som ofte avslorer modell (f.eks. iDRAC)."""
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        if tls:
            # Lokale enheter har selvsignerte sertifikater; vi leser bare banneret.
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            s = ctx.wrap_socket(s)
        s.settimeout(timeout)
        s.sendall(("GET / HTTP/1.0\r\nHost: %s\r\nUser-Agent: netscan\r\n\r\n" % ip).encode())
        data = b""
        while len(data) < 16384:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
    except (OSError, ssl.SSLError):
        return ""
    text = data.decode("utf-8", errors="replace")
    bits = []
    m = re.search(r"^Server:\s*(.+)$", text, re.I | re.M)
    if m:
        bits.append(m.group(1).strip())
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    if m and m.group(1).strip():
        bits.append('"%s"' % " ".join(m.group(1).split())[:50])
    return " ".join(bits)


def ssh_banner(ip, timeout=3):
    try:
        s = socket.create_connection((ip, 22), timeout=timeout)
        s.settimeout(timeout)
        line = s.recv(200).decode("utf-8", errors="replace").strip()
        s.close()
        return line.splitlines()[0][:50] if line else ""
    except (OSError, IndexError):
        return ""


def hostname_of(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return ""


def scan_host(ip, mac, oui, ports, timeout, banners, pool):
    open_ports = [p for p, ok in zip(ports, pool.map(
        lambda p: port_open(ip, p, timeout), ports)) if ok]
    info = []
    if banners:
        if 22 in open_ports:
            info.append(ssh_banner(ip))
        for p in open_ports:
            if p in (80, 8080, 8000, 3000, 5000, 9000):
                info.append(http_info(ip, p, False))
            elif p in (443, 8443, 8006, 9090):
                info.append(http_info(ip, p, True))
    vendor = vendor_of(mac, oui)
    info_text = "; ".join(dict.fromkeys(i for i in info if i))
    low = (vendor + " " + info_text).lower()
    is_server = any(v in low for v in SERVER_VENDORS) or "idrac" in low
    return {"ip": ip, "mac": mac or "", "vendor": vendor, "ports": open_ports,
            "info": info_text, "server": is_server}


def load_previous(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return set(json.load(fh))
    except (OSError, ValueError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Finn enheter paa lokalnettet med produsent og aapne porter.")
    ap.add_argument("subnet", nargs="?", help="f.eks. 192.168.5.0/24 (standard: eget /24-nett)")
    ap.add_argument("--host", help="undersok bare denne IP-adressen")
    ap.add_argument("--ports", help="kommaseparert portliste (standard: %d vanlige)" % len(PORTS))
    ap.add_argument("--vendor", help="vis bare enheter der produsent/info inneholder teksten")
    ap.add_argument("--timeout", type=float, default=0.7, help="sekunder per port (0.7)")
    ap.add_argument("--no-banner", action="store_true", help="ikke hent web-/ssh-banner")
    ap.add_argument("--no-names", action="store_true", help="ikke sla opp vertsnavn")
    ap.add_argument("--arp-file", help="les 'arp -a'-utdata fra fil i stedet for aa skanne")
    ap.add_argument("--oui-file", help="sti til IEEE oui.txt (standard: ~/.netscan/oui.txt)")
    ap.add_argument("--json", action="store_true", help="skriv resultatet som JSON")
    args = ap.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    try:
        ports = sorted({int(p) for p in args.ports.split(",")}) if args.ports else sorted(PORTS)
        if args.host:
            network = ipaddress.ip_network(args.host + "/32")
        elif args.subnet:
            network = ipaddress.ip_network(args.subnet, strict=False)
        elif args.arp_file:
            network = None
        else:
            me = local_ip()
            if not me:
                ap.error("fant ikke eget nett; oppgi f.eks. 192.168.5.0/24")
            network = ipaddress.ip_network(me + "/24", strict=False)
    except ValueError as exc:
        ap.error(str(exc))

    if network is not None and network.num_addresses > 4096:
        ap.error("nettet er for stort (maks /20)")

    if args.arp_file:
        with open(args.arp_file, encoding="utf-8", errors="replace") as fh:
            hosts = parse_arp(fh.read(), network)
    elif args.host:
        port_open(args.host, 80, 0.5)                 # utloser ARP-oppslag
        hosts = {args.host: parse_arp(read_arp_table()).get(args.host)}
    else:
        print("Skanner %s ..." % network, file=sys.stderr)
        wake_arp(network)
        hosts = parse_arp(read_arp_table(), network)

    if not hosts:
        print("Ingen enheter funnet.", file=sys.stderr)
        return 1

    oui = load_oui(args.oui_file)
    ordered = sorted(hosts, key=ipaddress.ip_address)
    print("Sjekker %d porter paa %d enhet(er) ..." % (len(ports), len(ordered)),
          file=sys.stderr)
    with ThreadPoolExecutor(max_workers=24) as outer, \
            ThreadPoolExecutor(max_workers=200) as inner:
        results = list(outer.map(
            lambda ip: scan_host(ip, hosts[ip], oui, ports, args.timeout,
                                 not args.no_banner, inner), ordered))
        if not args.no_names:
            futures = [outer.submit(hostname_of, ip) for ip in ordered]
            deadline = time.time() + 6
            for res, fut in zip(results, futures):
                try:
                    res["name"] = fut.result(timeout=max(0.1, deadline - time.time()))
                except Exception:                      # tidsavbrudd: hopp over navnet
                    res["name"] = ""
    for res in results:
        res.setdefault("name", "")

    state = None
    if network is not None and not args.host:
        state = os.path.join(CACHE_DIR, "last_%s.json" % str(network).replace("/", "_"))
        previous = load_previous(state)
        for res in results:
            res["new"] = previous is not None and res["mac"] not in previous
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(state, "w", encoding="utf-8") as fh:
                json.dump(sorted(r["mac"] for r in results), fh)
        except OSError:
            pass
    for res in results:
        res.setdefault("new", False)

    if args.vendor:
        needle = args.vendor.lower()
        results = [r for r in results
                   if needle in (r["vendor"] + " " + r["info"] + " " + r["name"]).lower()]

    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
        return 0

    if not results:
        print("Ingen enheter samsvarer med '%s'." % args.vendor)
        return 1

    print()
    print("%-3s %-15s %-17s %-34s %s" % ("", "IP", "MAC", "PRODUSENT", "AAPNE PORTER / INFO"))
    print("-" * 100)
    for r in results:
        flag = "NY" if r["new"] else ("SRV" if r["server"] else "")
        port_txt = ", ".join("%d/%s" % (p, PORTS.get(p, "?")) for p in r["ports"]) or "-"
        print("%-3s %-15s %-17s %-34s %s" % (flag, r["ip"], r["mac"] or "?",
                                              r["vendor"][:34], port_txt))
        extra = " | ".join(x for x in (r["name"], r["info"]) if x)
        if extra:
            print("%-3s %-15s %-17s   %s" % ("", "", "", extra))
    print("-" * 100)
    servers = [r["ip"] for r in results if r["server"]]
    news = [r["ip"] for r in results if r["new"]]
    print("%d enhet(er). Mulige servere (SRV): %s. Nye siden forrige skann (NY): %s."
          % (len(results), ", ".join(servers) or "ingen", ", ".join(news) or "ingen"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
