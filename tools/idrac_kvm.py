#!/usr/bin/env python3
"""idrac_kvm - start fjernkonsollen (skjerm/tastatur) paa en Dell iDRAC6 uten nettleser.

iDRAC6 bruker saa gammel kryptering at moderne nettlesere nekter. Dette skriptet
henter konsollprogrammet rett fra iDRAC og starter det med Java 8.

Krever: Python 3.8+ og Java 8 (f.eks. winget install EclipseAdoptium.Temurin.8.JRE).

Eksempler:
  python idrac_kvm.py 192.168.5.80
  python idrac_kvm.py 192.168.5.80 --check          # bare test forbindelsen
  python idrac_kvm.py 192.168.5.80 --java "C:\\sti\\til\\java.exe"
"""
import argparse
import getpass
import io
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import warnings
import zipfile

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".netscan", "idrac")
MAIN_CLASSES = ("com.avocent.idrac.kvm.Main", "com.avocent.idrac.kvm.Kvm")
MAIN_CLASS = MAIN_CLASSES[0]

# Slaar paa igjen de gamle algoritmene Java 8 har sperret, kun for denne ene prosessen.
JAVA_SECURITY_OVERRIDE = (
    "jdk.tls.disabledAlgorithms=\n"
    "jdk.certpath.disabledAlgorithms=\n"
    "jdk.jar.disabledAlgorithms=\n"
)


def legacy_tls_context():
    """TLS-kontekst som godtar det iDRAC6 tilbyr (TLS 1.0, svake chiffer, selvsignert)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1
        except (ValueError, AttributeError):
            pass
    for ciphers in ("ALL:@SECLEVEL=0", "ALL"):
        try:
            ctx.set_ciphers(ciphers)
            break
        except ssl.SSLError:
            continue
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    return ctx


def tls_probe(host, port, timeout=10):
    """Returner (protokoll, chiffer) som iDRAC forhandler frem."""
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with legacy_tls_context().wrap_socket(raw) as tls:
            return tls.version(), tls.cipher()[0]


def https_get(host, port, path, timeout=60):
    """Enkel HTTPS GET over gammel TLS. Returnerer (statuskode, innhold)."""
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with legacy_tls_context().wrap_socket(raw) as tls:
            tls.settimeout(timeout)
            req = "GET %s HTTP/1.0\r\nHost: %s\r\nUser-Agent: idrac_kvm\r\n\r\n" % (path, host)
            tls.sendall(req.encode("ascii"))
            chunks = []
            while True:
                try:
                    chunk = tls.recv(65536)
                except ssl.SSLError:          # gamle servere lukker uten TLS-avslutning
                    break
                if not chunk:
                    break
                chunks.append(chunk)
    data = b"".join(chunks)
    head, _, body = data.partition(b"\r\n\r\n")
    m = re.match(rb"HTTP/\d\.\d\s+(\d{3})", head)
    return (int(m.group(1)) if m else 0), body


def native_jars():
    """Navn paa jar-filene med plattformens innebygde biblioteker."""
    bits = "64" if sys.maxsize > 2 ** 32 else "32"
    system = platform.system()
    if system == "Windows":
        osname = "Win"
    elif system == "Darwin":
        osname, bits = "Mac", "64"
    else:
        osname = "Linux"
    return ["avctKVMIO%s%s.jar" % (osname, bits), "avctVM%s%s.jar" % (osname, bits)]


def download_viewer(host, port, workdir, force=False):
    """Hent avctKVM.jar og innebygde biblioteker. Returnerer (jar-sti, lib-mappe)."""
    libdir = os.path.join(workdir, "lib")
    os.makedirs(libdir, exist_ok=True)
    jar_path = os.path.join(workdir, "avctKVM.jar")

    if force or not os.path.exists(jar_path):
        print("Henter avctKVM.jar ...")
        status, body = https_get(host, port, "/software/avctKVM.jar")
        if status != 200 or not zipfile.is_zipfile(io.BytesIO(body)):
            raise RuntimeError("fikk ikke hentet avctKVM.jar (HTTP %s, %d byte)"
                               % (status, len(body)))
        with open(jar_path, "wb") as fh:
            fh.write(body)

    for name in native_jars():
        marker = os.path.join(libdir, name + ".ok")
        if os.path.exists(marker) and not force:
            continue
        print("Henter %s ..." % name)
        status, body = https_get(host, port, "/software/" + name)
        if status != 200 or not zipfile.is_zipfile(io.BytesIO(body)):
            print("  Advarsel: %s ikke tilgjengelig (HTTP %s). Tastatur/mus eller "
                  "virtuelle medier kan mangle." % (name, status))
            continue
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            for member in zf.namelist():
                base = os.path.basename(member)
                if not base or member.upper().startswith("META-INF"):
                    continue
                with open(os.path.join(libdir, base), "wb") as out:
                    out.write(zf.read(member))
        open(marker, "w").close()
    return jar_path, libdir


def find_main_class(jar_path):
    """Finn hovedklassen i konsollprogrammet. Returnerer (klassenavn, kandidater)."""
    with zipfile.ZipFile(jar_path) as zf:
        names = zf.namelist()
        manifest = ""
        if "META-INF/MANIFEST.MF" in names:
            manifest = zf.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
    classes = [n[:-6].replace("/", ".") for n in names
               if n.endswith(".class") and "$" not in n]
    m = re.search(r"^Main-Class:\s*(\S+)", manifest, re.M)
    if m and m.group(1) in classes:
        return m.group(1), classes
    for known in MAIN_CLASSES:
        if known in classes:
            return known, classes
    kvm = [c for c in classes if c.split(".")[-1].lower() in ("kvm", "main")]
    kvm.sort(key=lambda c: ("idrac" not in c.lower(), len(c)))
    return (kvm[0] if kvm else None), classes


def find_java(explicit=None):
    candidates = []
    if explicit:
        candidates.append(explicit)
    exe = "java.exe" if os.name == "nt" else "java"
    if os.environ.get("JAVA_HOME"):
        candidates.append(os.path.join(os.environ["JAVA_HOME"], "bin", exe))
    if os.name == "nt":
        for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
            for vendor in ("Eclipse Adoptium", "Java", "Temurin", "Zulu", "Amazon Corretto"):
                base = os.path.join(root, vendor)
                if os.path.isdir(base):
                    for entry in sorted(os.listdir(base)):
                        if re.match(r"(jre|jdk|zulu)-?(8|1\.8)", entry):   # Java 8
                            candidates.append(os.path.join(base, entry, "bin", exe))
    which = shutil.which("java")
    if which:
        candidates.append(which)
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def java_version(java):
    try:
        out = subprocess.run([java, "-version"], capture_output=True, timeout=30)
        text = (out.stderr + out.stdout).decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r'version "([^"]+)"', text)
    return m.group(1) if m else ""


def build_command(java, jar_path, libdir, override, host, user, password, kvm_port,
                  main_class=MAIN_CLASS):
    return [
        java,
        "-Djava.security.properties=" + override,
        "-Djava.library.path=" + libdir,
        "-cp", jar_path,
        main_class,
        "ip=" + host,
        "kmport=%d" % kvm_port,
        "vport=%d" % kvm_port,
        "user=" + user,
        "passwd=" + password,
        "apcp=1",
        "version=2",
        "vmprivilege=true",
        "helpurl=https://%s:443/help/contents.html" % host,
    ]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Start fjernkonsollen paa en Dell iDRAC6.")
    ap.add_argument("host", help="iDRAC-adresse, f.eks. 192.168.5.80")
    ap.add_argument("--user", default="root", help="brukernavn (standard: root)")
    ap.add_argument("--password", help="passord (sporres om hvis utelatt)")
    ap.add_argument("--port", type=int, default=443, help="webport (443)")
    ap.add_argument("--kvm-port", type=int, default=5900, help="konsollport (5900)")
    ap.add_argument("--java", help="sti til java/java.exe (Java 8)")
    ap.add_argument("--main-class", help="hovedklasse i avctKVM.jar (finnes automatisk)")
    ap.add_argument("--check", action="store_true", help="bare test forbindelsen og avslutt")
    ap.add_argument("--refresh", action="store_true", help="hent konsollprogrammet paa nytt")
    args = ap.parse_args(argv)

    print("Kobler til %s:%d ..." % (args.host, args.port))
    try:
        proto, cipher = tls_probe(args.host, args.port)
    except (OSError, ssl.SSLError) as exc:
        print("Fikk ikke kryptert forbindelse: %s" % exc)
        print("Sjekk adressen, og at Python-versjonen stotter gammel TLS (3.10 gjor det).")
        return 2
    print("  OK: %s med %s" % (proto, cipher))

    try:
        sock = socket.create_connection((args.host, args.kvm_port), timeout=5)
        sock.close()
        print("  OK: konsollport %d er aapen" % args.kvm_port)
    except OSError:
        print("  Advarsel: konsollport %d svarer ikke. Fjernkonsoll krever "
              "iDRAC6 Enterprise." % args.kvm_port)

    workdir = os.path.join(CACHE_DIR, re.sub(r"[^0-9A-Za-z.-]", "_", args.host))
    try:
        jar_path, libdir = download_viewer(args.host, args.port, workdir, args.refresh)
    except (OSError, ssl.SSLError, RuntimeError) as exc:
        print("Nedlasting feilet: %s" % exc)
        return 2
    print("  OK: konsollprogrammet ligger i %s" % workdir)

    main_class, classes = find_main_class(jar_path)
    if args.main_class:
        main_class = args.main_class
    if not main_class:
        print("Fant ingen hovedklasse i avctKVM.jar (%d klasser). Klasser med 'kvm' i navnet:"
              % len(classes))
        shown = [c for c in classes if "kvm" in c.lower()][:40] or classes[:40]
        for c in shown:
            print("   " + c)
        print("Lim inn denne listen, eller prov --main-class <navn>.")
        return 4
    print("  Hovedklasse: %s (%d klasser i jar-filen)" % (main_class, len(classes)))

    java = find_java(args.java)
    if not java:
        print("Fant ikke Java. Installer Java 8 og kjor paa nytt:")
        print("  winget install EclipseAdoptium.Temurin.8.JRE")
        print("Eller oppgi stien med --java.")
        return 3
    version = java_version(java)
    print("  Java: %s (versjon %s)" % (java, version or "ukjent"))
    if version and not version.startswith("1.8"):
        print("  Advarsel: iDRAC6-konsollen er laget for Java 8. Nyere versjoner feiler ofte.")

    if args.check:
        print("Alt klart. Kjor uten --check for aa starte konsollen.")
        return 0

    override = os.path.join(workdir, "java.security.override")
    with open(override, "w", encoding="ascii") as fh:
        fh.write(JAVA_SECURITY_OVERRIDE)

    password = args.password
    if password is None:
        password = getpass.getpass("Passord for %s@%s: " % (args.user, args.host))

    cmd = build_command(java, jar_path, libdir, override, args.host,
                        args.user, password, args.kvm_port, main_class)
    print("Starter fjernkonsollen. Lukk konsollvinduet for aa avslutte.")
    try:
        return subprocess.call(cmd, cwd=workdir)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
