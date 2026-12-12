#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Installiert OpenWrt automatisiert auf einer AVM FRITZ!Box 7520 / 7530.

Ersetzt die manuelle Anleitung (Python, TFTPD64, WinSCP, PuTTY). Ablauf:

    1. Voraussetzungen pruefen (Dateien, ssh/scp, Adapter, Admin-Rechte)
    2. IP-Adressen auf dem LAN-Adapter setzen (werden am Ende zurueckgestellt)
    3. U-Boot per eva_ramboot.py in den RAM der FRITZ!Box laden
    4. initramfs-Image ueber einen eingebauten TFTP-Server ausliefern
       (FRITZ7520.bin und FRITZ7530.bin werden beide bedient -> kein Raten)
    5. Warten, bis OpenWrt (initramfs) per SSH erreichbar ist
    6. U-Boot + Sysupgrade-Image per scp kopieren und Dateigroessen pruefen
    7. U-Boot schreiben, AVM-Partitionen loeschen, sysupgrade ausfuehren

Einziger manueller Schritt: den Router aus- und wieder einschalten.

Start (Eingabeaufforderung / PowerShell ALS ADMINISTRATOR):
    python install_openwrt_fritzbox.py

Es wird nur die Python-Standardbibliothek verwendet. Von Windows werden
lediglich die ohnehin vorhandenen Programme benutzt:
    netsh.exe, powershell.exe (Netzwerk-Abfragen), ssh.exe + scp.exe (OpenSSH-Client)

ACHTUNG: Die AVM-Firmware wird dauerhaft ueberschrieben. Nur fuer
FRITZ!Box 7520 / 7530 (NICHT 7530 AX). Benutzung auf eigene Gefahr.
"""

import ctypes
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

# =====================================================================
#  HIER ANPASSEN
# =====================================================================

# Name des LAN-Adapters, an dem die FRITZ!Box (LAN 1) haengt.
# Anzeigen lassen mit:  powershell Get-NetAdapter
ADAPTER_NAME = "Ethernet"

# Dateien (Pfade anpassen). Das "r" vor dem String ist wichtig (Backslashes).
ITB_PATH = Path(r"C:\openwrt\openwrt-25.12.6-ipq40xx-generic-avm_fritzbox-7530-initramfs-uImage.itb")
SYSUPGRADE_PATH = Path(r"C:\openwrt\openwrt-25.12.6-ipq40xx-generic-avm_fritzbox-7530-squashfs-sysupgrade.bin")
UBOOT_PATH = Path(r"C:\openwrt\uboot-fritz7530.bin")
EVA_RAMBOOT_PATH = Path(r"C:\openwrt\eva_ramboot.py")

# =====================================================================
#  Feste Werte der Prozedur (normalerweise nicht aendern)
# =====================================================================

PC_IP_EVA = "192.168.178.10"    # Rechner-IP fuer die Phase mit dem AVM-Bootloader
EVA_IP = "192.168.178.1"        # IP der FRITZ!Box im AVM-Bootloader
PC_IP_TFTP = "192.168.1.70"     # Rechner-IP fuer TFTP / OpenWrt
ROUTER_IP = "192.168.1.1"       # IP der FRITZ!Box nach U-Boot- bzw. OpenWrt-Start
NETMASK = "255.255.255.0"
PREFIX_LENGTH = 24

# Dateinamen, unter denen U-Boot das Image anfragt (je nach Modell)
TFTP_FILE_NAMES = ["FRITZ7520.bin", "FRITZ7530.bin"]

FIREWALL_RULE_NAME = "OpenWrt-Flash-TFTP-temp"


# =====================================================================
#  Ausgabe-Hilfsfunktionen (farbige Konsole)
# =====================================================================

# Dieser Trick schaltet die ANSI-Farbcodes in der Windows-Konsole ein.
import os
os.system("")

CYAN, GREEN, YELLOW, RED, GRAY, RESET = (
    "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[90m", "\033[0m")


def step(text):
    """Ueberschrift eines Hauptschritts."""
    print(f"\n{CYAN}=== {text} ==={RESET}")


def info(text):
    print(f"  {text}")


def ok(text):
    print(f"  {GREEN}[OK] {text}{RESET}")


def warn(text):
    print(f"  {YELLOW}[!] {text}{RESET}")


class FlashError(Exception):
    """Wird bei jedem erwarteten Fehler geworfen; main() zeigt die Meldung an."""


# =====================================================================
#  Windows-Netzwerk: Abfragen und Einstellen
# =====================================================================

def run_powershell(command, check=True):
    """
    Fuehrt einen PowerShell-Befehl aus und gibt dessen Ausgabe als Text zurueck.

    Wir nutzen PowerShell nur fuer Netzwerk-Cmdlets (Get-NetAdapter usw.),
    weil die Ausgabe von 'netsh' je nach Windows-Sprache anders aussieht.
    check=True  -> bei einem Fehler wird FlashError geworfen
    check=False -> Fehler werden ignoriert (fuer Aufraeumarbeiten)
    """
    preference = "Stop" if check else "SilentlyContinue"
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         f"$ErrorActionPreference='{preference}'; {command}"],
        capture_output=True, text=True, errors="replace")
    if check and result.returncode != 0:
        raise FlashError(f"PowerShell-Befehl fehlgeschlagen: {command}\n{result.stderr.strip()}")
    return result.stdout.strip()


def run_netsh(*args):
    """Fuehrt 'netsh' mit den uebergebenen Argumenten aus."""
    result = subprocess.run(["netsh.exe", *args], capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        raise FlashError(f"netsh {' '.join(args)} fehlgeschlagen: {result.stdout.strip()}")


def adapter_status(name):
    """Liefert den Status des Adapters, z. B. 'Up' oder 'Disconnected' (leer = nicht gefunden)."""
    return run_powershell(
        f"(Get-NetAdapter -Name '{name}' -ErrorAction SilentlyContinue).Status", check=False)


def wait_for_link(name, want_up, timeout_sec):
    """Wartet, bis der Netzwerk-Link des Adapters 'Up' (want_up=True) bzw. 'Down' ist."""
    start = time.time()
    while time.time() - start < timeout_sec:
        status = adapter_status(name)
        if status and (status == "Up") == want_up:
            return True
        time.sleep(0.2)
    return False


def find_conflicting_adapters(adapter_name):
    """Sucht andere Adapter (z. B. WLAN), die schon 192.168.178.x oder 192.168.1.x nutzen."""
    output = run_powershell(
        "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.InterfaceAlias -ne '{adapter_name}' -and "
        "($_.IPAddress -like '192.168.178.*' -or $_.IPAddress -like '192.168.1.*') } | "
        "ForEach-Object { \"$($_.InterfaceAlias) ($($_.IPAddress))\" }",
        check=False)
    return [line for line in output.splitlines() if line.strip()]


def prepare_network(adapter_name):
    """
    Setzt die zwei benoetigten IP-Adressen auf den Adapter.
    Gibt die urspruenglichen Einstellungen zurueck, damit sie spaeter wiederhergestellt werden koennen.
    """
    # Aktuellen Zustand merken: war DHCP an? Wie viele Duplicate-Address-Detection-Versuche?
    state = run_powershell(
        f"$i = Get-NetIPInterface -InterfaceAlias '{adapter_name}' -AddressFamily IPv4; "
        "\"$($i.Dhcp)|$($i.DadTransmits)\"")
    dhcp_text, dad_text = state.split("|")
    dhcp_was_enabled = (dhcp_text == "Enabled")
    dad_old = int(dad_text) if dad_text.isdigit() else None

    # Bei DHCP zuerst auf statische IP umstellen (sonst kann man keine 2. IP anhaengen).
    if dhcp_was_enabled:
        run_netsh("interface", "ip", "set", "address", f"name={adapter_name}",
                  "static", PC_IP_EVA, NETMASK)
        time.sleep(2)

    # DAD abschalten, damit die IPs sofort nutzbar sind (kein Warten auf Adress-Pruefung).
    run_powershell(f"Set-NetIPInterface -InterfaceAlias '{adapter_name}' "
                   "-AddressFamily IPv4 -DadTransmits 0")

    # Beide IPs hinzufuegen, falls sie noch nicht vorhanden sind.
    for ip in (PC_IP_EVA, PC_IP_TFTP):
        run_powershell(
            f"if (-not (Get-NetIPAddress -InterfaceAlias '{adapter_name}' -IPAddress '{ip}' "
            "-ErrorAction SilentlyContinue)) { "
            f"New-NetIPAddress -InterfaceAlias '{adapter_name}' -IPAddress '{ip}' "
            f"-PrefixLength {PREFIX_LENGTH} | Out-Null }}")

    ok(f"Adapter '{adapter_name}' hat jetzt {PC_IP_EVA} und {PC_IP_TFTP} (Subnetz {NETMASK}).")
    return dhcp_was_enabled, dad_old


def restore_network(adapter_name, dhcp_was_enabled, dad_old):
    """Entfernt die temporaeren IPs und stellt DAD sowie DHCP wieder her (Fehler werden ignoriert)."""
    for ip in (PC_IP_EVA, PC_IP_TFTP):
        run_powershell(f"Remove-NetIPAddress -InterfaceAlias '{adapter_name}' "
                       f"-IPAddress '{ip}' -Confirm:$false", check=False)
    if dad_old is not None:
        run_powershell(f"Set-NetIPInterface -InterfaceAlias '{adapter_name}' "
                       f"-AddressFamily IPv4 -DadTransmits {dad_old}", check=False)
    if dhcp_was_enabled:
        run_powershell(f"Set-NetIPInterface -InterfaceAlias '{adapter_name}' "
                       "-AddressFamily IPv4 -Dhcp Enabled", check=False)


def add_firewall_rule():
    """Erlaubt eingehendes UDP/69 (TFTP) von der FRITZ!Box. Wird am Ende wieder entfernt."""
    remove_firewall_rule()
    subprocess.run(
        ["netsh.exe", "advfirewall", "firewall", "add", "rule",
         f"name={FIREWALL_RULE_NAME}", "dir=in", "action=allow", "protocol=UDP",
         "localport=69", f"remoteip={ROUTER_IP}", "profile=any"],
        capture_output=True)


def remove_firewall_rule():
    subprocess.run(
        ["netsh.exe", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE_NAME}"],
        capture_output=True)


# =====================================================================
#  TCP-Hilfsfunktionen
# =====================================================================

def tcp_port_open(ip, port, timeout=1.0):
    """True, wenn sich eine TCP-Verbindung zu ip:port aufbauen laesst."""
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_tcp(ip, port, timeout_sec):
    """Wartet, bis ip:port erreichbar ist."""
    start = time.time()
    while time.time() - start < timeout_sec:
        if tcp_port_open(ip, port):
            return True
        time.sleep(0.5)
    return False


# =====================================================================
#  Minimaler TFTP-Server (nur Lesen, mit blksize/tsize-Optionen)
# =====================================================================

# Rueckgabewerte von receive_ack()
ACK_TIMEOUT = -1
ACK_ERROR = -2
ACK_OTHER = -3


def receive_ack(sock):
    """
    Wartet auf ein Antwortpaket des Clients.
    Rueckgabe: Blocknummer (>= 0) bei ACK, sonst ACK_TIMEOUT / ACK_ERROR / ACK_OTHER.
    """
    try:
        packet = sock.recv(1024)
    except OSError:                      # Timeout oder Verbindungsfehler
        return ACK_TIMEOUT
    if len(packet) >= 4 and packet[1] == 4:      # Opcode 4 = ACK
        return int.from_bytes(packet[2:4], "big")
    if len(packet) >= 2 and packet[1] == 5:      # Opcode 5 = Fehlerpaket
        return ACK_ERROR
    return ACK_OTHER


def send_tftp_file(client_addr, data, options):
    """
    Schickt 'data' an den TFTP-Client. Fuer die Uebertragung wird (wie in TFTP ueblich)
    ein neuer Socket mit eigenem Port benutzt. Gibt True zurueck, wenn alles ankam.
    """
    # --- Optionen des Clients auswerten (blksize, tsize) -> werden mit OACK bestaetigt
    block_size = 512
    accepted_options = []
    for i in range(0, len(options) - 1, 2):
        key, value = options[i].lower(), options[i + 1]
        if key == "blksize":
            try:
                size = int(value)
            except ValueError:
                size = 512
            size = min(size, 1468)          # passt in ein normales Ethernet-Paket
            if size < 8:
                size = 512
            block_size = size
            accepted_options += ["blksize", str(size)]
        elif key == "tsize":
            accepted_options += ["tsize", str(len(data))]

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((PC_IP_TFTP, 0))
        sock.settimeout(2.0)
        sock.connect(client_addr)

        # --- Falls Optionen angefragt wurden: OACK senden und auf ACK 0 warten
        if accepted_options:
            oack = b"\x00\x06" + b"".join(o.encode("ascii") + b"\x00" for o in accepted_options)
            acknowledged = False
            for _ in range(5):                       # bis zu 5 Versuche
                sock.send(oack)
                while True:
                    ack = receive_ack(sock)
                    if ack == 0:
                        acknowledged = True
                        break
                    if ack == ACK_ERROR:
                        return False
                    if ack == ACK_TIMEOUT:
                        break                        # erneut senden
                if acknowledged:
                    break
            if not acknowledged:
                return False

        # --- Datenbloecke nacheinander senden, jeden einzeln bestaetigen lassen
        total = len(data)
        offset = 0
        block_index = 0
        while True:
            chunk = data[offset:offset + block_size]
            block_no = (block_index + 1) & 0xFFFF     # Blocknummer ist 16 Bit
            packet = struct.pack("!HH", 3, block_no) + chunk   # Opcode 3 = DATA

            acknowledged = False
            for _ in range(6):                        # bis zu 6 Wiederholungen
                sock.send(packet)
                while True:
                    ack = receive_ack(sock)
                    if ack == block_no:
                        acknowledged = True
                        break
                    if ack == ACK_ERROR:
                        return False
                    if ack == ACK_TIMEOUT:
                        break
                    # alles andere (z. B. doppeltes ACK) ignorieren und weiter warten
                if acknowledged:
                    break
            if not acknowledged:
                return False

            offset += len(chunk)
            block_index += 1
            if block_index % 500 == 0:
                percent = int(100 * offset / max(1, total))
                print(f"\r  TFTP-Upload: {percent} %   ", end="", flush=True)
            if len(chunk) < block_size:               # letzter (kurzer) Block -> fertig
                break
        print("\r  TFTP-Upload: 100 %   ")
        return True
    finally:
        sock.close()


def serve_tftp(files, timeout_sec):
    """
    Wartet auf Read-Requests der FRITZ!Box (Port 69) und liefert die passende Datei aus.
    files = {Dateiname: Bytes}. Rueckgabe True, sobald eine Uebertragung vollstaendig war.
    """
    deadline = time.time() + timeout_sec

    # --- Port 69 oeffnen (ggf. warten, falls z. B. noch TFTPD64 laeuft)
    listener = None
    while listener is None and time.time() < deadline:
        candidate = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            candidate.bind(("0.0.0.0", 69))
            listener = candidate
        except OSError:
            candidate.close()
            warn("UDP-Port 69 ist belegt (laeuft noch TFTPD64 o. ae.?). Neuer Versuch ...")
            time.sleep(2)
    if listener is None:
        return False

    try:
        info("TFTP-Server wartet auf Anfrage der FRITZ!Box (alle ~5 s) ...")
        while time.time() < deadline:
            # Kurz warten, damit die Schleife die Deadline regelmaessig pruefen kann
            ready, _, _ = select.select([listener], [], [], 0.5)
            if not ready:
                continue
            data, client_addr = listener.recvfrom(2048)
            if len(data) < 4 or data[1] != 1:         # nur Read-Requests (Opcode 1)
                continue

            # Paketaufbau: Opcode | Dateiname\0 | Modus\0 | [Option\0 Wert\0]...
            parts = [p.decode("ascii", "replace") for p in data[2:].split(b"\x00")]
            if parts and parts[-1] == "":
                parts.pop()
            requested = re.split(r"[\\/]", parts[0])[-1]      # nur der Dateiname, ohne Pfad
            options = parts[2:]

            # Dateiname ohne Beachtung der Gross-/Kleinschreibung suchen
            payload = None
            for name, content in files.items():
                if name.lower() == requested.lower():
                    payload = content

            if payload is None:
                warn(f"Angefragte Datei '{requested}' unbekannt - Fehlerpaket gesendet.")
                listener.sendto(struct.pack("!HH", 5, 1) + b"File not found\x00", client_addr)
                continue

            size_mb = round(len(payload) / 1024 / 1024, 1)
            info(f"'{requested}' angefragt von {client_addr[0]} - Uebertragung ({size_mb} MB) ...")
            if send_tftp_file(client_addr, payload, options):
                return True
            warn("Uebertragung unvollstaendig, warte auf erneute Anfrage ...")
        return False
    finally:
        listener.close()


# =====================================================================
#  SSH / SCP (ueber die in Windows enthaltenen OpenSSH-Programme)
# =====================================================================

class SshSession:
    """Kleiner Wrapper um ssh.exe / scp.exe fuer den Router (Benutzer root)."""

    def __init__(self):
        # BatchMode = niemals nach Passwort fragen. Wird bei Bedarf abgeschaltet (siehe Schritt 5).
        self.batch = True

    def _options(self):
        # Host-Key-Pruefung aus: der Router bekommt bei jeder Installation einen neuen Schluessel.
        opts = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=NUL",
                "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10"]
        if self.batch:
            opts += ["-o", "BatchMode=yes"]
        return opts

    @staticmethod
    def _run(command):
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")
        return result.returncode, result.stdout.strip()

    def command(self, remote_command):
        """Fuehrt einen Befehl auf dem Router aus. Rueckgabe: (Exitcode, Ausgabe)."""
        return self._run(["ssh.exe", *self._options(), f"root@{ROUTER_IP}", remote_command])

    def copy(self, local, remote):
        """Kopiert eine Datei auf den Router. -O = klassisches SCP (initramfs hat keinen SFTP-Server)."""
        return self._run(["scp.exe", "-O", *self._options(), str(local), f"root@{ROUTER_IP}:{remote}"])

    def send_verified(self, local, remote):
        """Kopiert eine Datei und vergleicht danach die Dateigroesse lokal und auf dem Router."""
        local = Path(local)
        expected = local.stat().st_size
        code, output = self.copy(local, remote)
        if code != 0:
            raise FlashError(f"scp fehlgeschlagen ({local}): {output}")
        _, size_text = self.command(f"wc -c < {remote}")
        try:
            remote_size = int(size_text.strip())
        except ValueError:
            remote_size = -1
        if remote_size != expected:
            raise FlashError(f"Dateigroesse stimmt nicht ({remote}): lokal {expected}, "
                             f"Router {remote_size}. Abbruch, nichts wurde geflasht.")
        ok(f"{local.name} -> {remote} ({expected} Bytes, geprueft)")


# =====================================================================
#  Die einzelnen Schritte der Prozedur
# =====================================================================

def check_prerequisites():
    """Schritt 1: Alles pruefen, bevor irgendetwas veraendert wird."""
    step("1/7 Voraussetzungen pruefen")

    # Adminrechte werden fuer IP-Konfiguration, Firewall und Port 69 gebraucht.
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise FlashError("Bitte die Eingabeaufforderung / PowerShell 'Als Administrator' starten.")

    # Alle vier Dateien muessen existieren.
    for file in (ITB_PATH, SYSUPGRADE_PATH, UBOOT_PATH, EVA_RAMBOOT_PATH):
        if not Path(file).is_file():
            raise FlashError(f"Datei nicht gefunden: {file}")

    # Plausibilitaetspruefungen der Dateinamen (nur Warnungen, ausser 7530 AX).
    if ITB_PATH.suffix.lower() != ".itb":
        warn("Das initramfs-Image sollte die Endung .itb haben.")
    if "initramfs" not in ITB_PATH.name:
        warn('Der Name der .itb-Datei enthaelt nicht "initramfs" - richtige Datei gewaehlt?')
    if "sysupgrade" not in SYSUPGRADE_PATH.name:
        warn('Der Name der .bin-Datei enthaelt nicht "sysupgrade" - richtige Datei gewaehlt?')
    if re.search(r"7530-?ax", ITB_PATH.name, re.IGNORECASE):
        raise FlashError("FRITZ!Box 7530 AX wird nicht unterstuetzt.")

    # Dieses Skript laeuft selbst mit Python und startet damit auch eva_ramboot.py.
    if sys.version_info < (3, 8):
        raise FlashError("Python 3.8 oder neuer erforderlich.")
    ok(f"Python {sys.version_info.major}.{sys.version_info.minor} ({sys.executable})")

    # OpenSSH-Client (ssh.exe / scp.exe) muss installiert sein.
    for tool in ("ssh.exe", "scp.exe"):
        if shutil.which(tool) is None:
            raise FlashError(f"{tool} nicht gefunden. Windows-Feature 'OpenSSH-Client' installieren "
                             "(Einstellungen > Apps > Optionale Features).")

    # Adapter vorhanden?
    if not adapter_status(ADAPTER_NAME):
        print(run_powershell("Get-NetAdapter | Format-Table Name, InterfaceDescription, Status | Out-String"))
        raise FlashError(f"Adapter '{ADAPTER_NAME}' nicht gefunden. Oben den richtigen Namen ablesen "
                         "und oben im Skript bei ADAPTER_NAME eintragen.")

    # Andere Adapter im gleichen Subnetz wuerden das Routing durcheinanderbringen.
    conflicts = find_conflicting_adapters(ADAPTER_NAME)
    if conflicts:
        raise FlashError("Andere Adapter nutzen bereits 192.168.178.x bzw. 192.168.1.x: "
                         f"{', '.join(conflicts)}. Bitte WLAN/andere Netzwerkadapter vorher deaktivieren.")
    ok(f"Dateien, OpenSSH und Adapter '{ADAPTER_NAME}' sind in Ordnung.")

    print()
    print(f"{YELLOW}Die AVM-Firmware wird auf der FRITZ!Box dauerhaft durch OpenWrt ersetzt.{RESET}")
    input("Mit Enter fortfahren (Strg+C = Abbruch) ")


def load_uboot_into_ram():
    """Schritt 3: Router aus-/einschalten lassen und U-Boot per eva_ramboot.py in den RAM laden."""
    step("3/7 Router einschalten und U-Boot in den RAM laden")
    print(f"\n  {YELLOW}>> Router jetzt AUSSCHALTEN (Netzteil abziehen) und mit LAN 1 verbinden.{RESET}")

    # Zuerst warten, bis der Link wegfaellt - so wissen wir, dass wirklich ausgeschaltet wurde.
    if adapter_status(ADAPTER_NAME) == "Up":
        info("Warte, bis der Link des Adapters abfaellt (Router aus / Kabel getrennt) ...")
        if not wait_for_link(ADAPTER_NAME, want_up=False, timeout_sec=180):
            raise FlashError("Link ist nicht abgefallen. Ist der Router wirklich ausgeschaltet?")
    else:
        info("Link ist bereits down (Router aus) - gut.")

    print(f"  {YELLOW}>> Jetzt den Router EINSCHALTEN. Das Skript erkennt den Link automatisch.{RESET}")
    if not wait_for_link(ADAPTER_NAME, want_up=True, timeout_sec=300):
        raise FlashError("Kein Link innerhalb von 5 Minuten erkannt. Kabel an LAN 1?")
    info("Link erkannt - starte eva_ramboot.py (wiederholt bis zum Erfolg) ...")

    # Der AVM-Bootloader ist nur wenige Sekunden ansprechbar -> ständig neu versuchen.
    deadline = time.time() + 180
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        try:
            result = subprocess.run(
                [sys.executable, str(EVA_RAMBOOT_PATH), "--offset", "0x85000000", EVA_IP, str(UBOOT_PATH)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=30)
            text = result.stdout
        except subprocess.TimeoutExpired:
            text = ""
        if "MEDIA_SDRAM" in text:                  # Erfolgsmeldung von eva_ramboot.py
            print(f"{GRAY}{text}{RESET}")
            ok(f"U-Boot wurde in den RAM der FRITZ!Box geladen (Versuch {attempt}).")
            return
        print(".", end="", flush=True)
        time.sleep(0.4)
    print()
    raise FlashError(f"U-Boot konnte nicht geladen werden (Versuche: {attempt}). "
                     "Router aus/an und Skript erneut starten.")


def transfer_initramfs():
    """Schritt 4: initramfs-Image per TFTP an U-Boot ausliefern."""
    step("4/7 initramfs-Image per TFTP uebertragen")
    image = ITB_PATH.read_bytes()
    # Dasselbe Image unter beiden moeglichen Namen anbieten -> kein Raten noetig.
    files = {name: image for name in TFTP_FILE_NAMES}
    if not serve_tftp(files, timeout_sec=600):
        raise FlashError("TFTP-Uebertragung nicht abgeschlossen (Timeout nach 10 Minuten).")
    ok("initramfs-Image vollstaendig uebertragen. Router startet OpenWrt im RAM ...")


def connect_ssh():
    """Schritt 5: Warten, bis das OpenWrt-initramfs per SSH antwortet."""
    step("5/7 Warten auf OpenWrt (SSH)")
    if not wait_for_tcp(ROUTER_IP, 22, timeout_sec=300):
        raise FlashError(f"Router unter {ROUTER_IP} nicht per SSH erreichbar (Timeout 5 Minuten).")
    time.sleep(5)                                  # dem SSH-Dienst kurz Zeit geben

    ssh = SshSession()
    _, output = ssh.command("echo ok")
    if "ok" not in output:
        # Manche Windows-ssh-Versionen verlangen trotz leerem Passwort eine Eingabe -> dann mit Rueckfrage.
        ssh.batch = False
        warn("Login ohne Passwort-Abfrage nicht moeglich - falls nach einem Passwort gefragt wird: "
             "einfach Enter druecken.")
        _, output = ssh.command("echo ok")
        if "ok" not in output:
            raise FlashError(f"SSH-Login fehlgeschlagen: {output}")
    ok("SSH-Verbindung zu OpenWrt (initramfs) steht.")
    return ssh


def flash_router(ssh):
    """Schritte 6 und 7: Dateien kopieren, pruefen und dann flashen."""
    step("6/7 Dateien auf den Router kopieren und pruefen")
    ssh.send_verified(UBOOT_PATH, "/tmp/uboot.bin")
    ssh.send_verified(SYSUPGRADE_PATH, "/tmp/sysupgrade.bin")

    step("7/7 Flashen (nicht unterbrechen, Router nicht vom Strom trennen!)")
    # Die Befehle sind mit && verkettet: schlaegt einer fehl, werden die folgenden nicht ausgefuehrt.
    # "FLASH_STEP_OK" wird nur ausgegeben, wenn U-Boot geschrieben und AVM-Partitionen geloescht wurden;
    # erst danach startet sysupgrade.
    flash_command = ("mtd write /tmp/uboot.bin uboot0 && mtd write /tmp/uboot.bin uboot1 && "
                     "ubirmvol /dev/ubi0 --name=avm_filesys_0 && ubirmvol /dev/ubi0 --name=avm_filesys_1 && "
                     "echo FLASH_STEP_OK && sysupgrade -n /tmp/sysupgrade.bin")
    _, output = ssh.command(flash_command)
    print(f"{GRAY}{output}{RESET}")
    if "FLASH_STEP_OK" not in output:
        raise FlashError("Bootloader schreiben / AVM-Partitionen loeschen ist fehlgeschlagen "
                         "(Ausgabe oben). sysupgrade wurde NICHT gestartet.")
    ok("sysupgrade gestartet - Router schreibt OpenWrt und startet neu (dauert ca. 2-4 Minuten).")


def wait_for_reboot():
    """Wartet, bis der Router nach dem Flashen neu gestartet und wieder per SSH erreichbar ist."""
    info("Warte auf Neustart ...")
    start = time.time()
    # Erst warten, bis SSH verschwindet (Router faehrt herunter) ...
    while tcp_port_open(ROUTER_IP, 22, timeout=0.8) and time.time() - start < 90:
        time.sleep(1)
    # ... dann, bis das frisch installierte OpenWrt antwortet.
    if not wait_for_tcp(ROUTER_IP, 22, timeout_sec=420):
        raise FlashError("Nach dem Neustart ist der Router nicht per SSH erreichbar. "
                         "Spaeter manuell pruefen: http://192.168.1.1/")

    print()
    print(f"{GREEN}FERTIG: OpenWrt laeuft auf der FRITZ!Box.{RESET}")
    print(f"  Weboberflaeche: http://{ROUTER_IP}/   (Benutzer root, Passwort leer)")
    print("  Bitte direkt ein Root-Passwort setzen (LuCI: System > Administration).")


# =====================================================================
#  Hauptprogramm
# =====================================================================

def main():
    network_changed = False
    dhcp_was_enabled = False
    dad_old = None
    exit_code = 0

    try:
        check_prerequisites()                                   # Schritt 1

        step("2/7 Netzwerk vorbereiten")                        # Schritt 2
        dhcp_was_enabled, dad_old = prepare_network(ADAPTER_NAME)
        network_changed = True
        add_firewall_rule()

        load_uboot_into_ram()                                   # Schritt 3
        transfer_initramfs()                                    # Schritt 4
        ssh = connect_ssh()                                     # Schritt 5
        flash_router(ssh)                                       # Schritte 6 + 7
        wait_for_reboot()
    except FlashError as error:
        print(f"\n{RED}FEHLER: {error}{RESET}")
        exit_code = 1
    except KeyboardInterrupt:
        print(f"\n{RED}Abgebrochen.{RESET}")
        exit_code = 1
    finally:
        # Wird IMMER ausgefuehrt, auch bei Fehlern: Netzwerk und Firewall wieder in den Ausgangszustand.
        print()
        info("Raeume auf (IP-Adressen, Firewall-Regel) ...")
        remove_firewall_rule()
        if network_changed:
            restore_network(ADAPTER_NAME, dhcp_was_enabled, dad_old)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
