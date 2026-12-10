#Requires -Version 5.1
#Requires -RunAsAdministrator
<#
.SYNOPSIS
  Installiert OpenWrt automatisiert auf einer AVM FRITZ!Box 7520 / 7530.

.DESCRIPTION
  Ersetzt die manuelle Anleitung (Python, TFTPD64, WinSCP, PuTTY):
    1. setzt die benoetigten IP-Adressen auf dem LAN-Adapter (und stellt sie am Ende zurueck)
    2. laedt U-Boot per eva_ramboot.py in den RAM der FRITZ!Box
    3. liefert das initramfs-Image ueber einen eingebauten TFTP-Server aus
       (FRITZ7520.bin und FRITZ7530.bin werden beide bedient, Raten entfaellt)
    4. kopiert U-Boot + Sysupgrade-Image per scp, prueft die Dateigroessen
    5. schreibt U-Boot, loescht die AVM-Partitionen und fuehrt sysupgrade aus

  Einziger manueller Schritt: den Router aus- und wieder einschalten (laesst sich nicht automatisieren).

  Start (PowerShell als Administrator):
    powershell -ExecutionPolicy Bypass -File .\Install-OpenWrt-Fritzbox.ps1

  ACHTUNG: Die AVM-Firmware wird dauerhaft ueberschrieben. Nur fuer FRITZ!Box 7520 / 7530
  (NICHT 7530 AX). Benutzung auf eigene Gefahr.
#>

# ======================= HIER ANPASSEN =======================
# Name des LAN-Adapters, an dem die FRITZ!Box (LAN 1) haengt.
# Anzeigen lassen mit:  Get-NetAdapter
$AdapterName     = 'Ethernet'

# Dateien (Pfade anpassen):
$ItbPath         = 'C:\openwrt\openwrt-25.12.6-ipq40xx-generic-avm_fritzbox-7530-initramfs-uImage.itb'
$SysupgradePath  = 'C:\openwrt\openwrt-25.12.6-ipq40xx-generic-avm_fritzbox-7530-squashfs-sysupgrade.bin'
$UbootPath       = 'C:\openwrt\uboot-fritz7530.bin'
$EvaRambootPath  = 'C:\openwrt\eva_ramboot.py'
$PythonExePath   = 'C:\Users\stixi\AppData\Local\Programs\Python\Python310\python.exe'
# =============================================================

$ErrorActionPreference = 'Stop'

# Feste Werte der Prozedur (normalerweise nicht aendern)
$PcIpEva    = '192.168.178.10'   # Rechner-IP fuer die Phase mit dem AVM-Bootloader
$EvaIp      = '192.168.178.1'    # IP der FRITZ!Box im AVM-Bootloader
$PcIpTftp   = '192.168.1.70'     # Rechner-IP fuer TFTP / OpenWrt
$RouterIp   = '192.168.1.1'      # IP der FRITZ!Box nach dem U-Boot- bzw. OpenWrt-Start
$ServedNames = @('FRITZ7520.bin', 'FRITZ7530.bin')

$script:Batch = $true

# ---------------------------- Hilfsfunktionen ----------------------------
function Write-Step([string]$Text) { Write-Host ""; Write-Host "=== $Text ===" -ForegroundColor Cyan }
function Write-Info([string]$Text) { Write-Host "  $Text" }
function Write-Ok([string]$Text)   { Write-Host "  [OK] $Text" -ForegroundColor Green }
function Write-Warn([string]$Text) { Write-Host "  [!] $Text" -ForegroundColor Yellow }

function Wait-LinkState([string]$Name, [string]$State, [int]$TimeoutSec) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $TimeoutSec) {
        $a = Get-NetAdapter -Name $Name -ErrorAction SilentlyContinue
        if ($a) {
            $isUp = ($a.Status -eq 'Up')
            if (($State -eq 'Up') -eq $isUp) { return $true }
        }
        Start-Sleep -Milliseconds 150
    }
    return $false
}

function Test-Tcp([string]$Ip, [int]$Port, [int]$Ms = 1000) {
    $c = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $c.BeginConnect($Ip, $Port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne($Ms) -and $c.Connected) {
            $c.EndConnect($iar)
            return $true
        }
        return $false
    } catch { return $false } finally { $c.Close() }
}

function Wait-Tcp([string]$Ip, [int]$Port, [int]$TimeoutSec) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $TimeoutSec) {
        if (Test-Tcp $Ip $Port 1000) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Get-CStrings([byte[]]$Data, [int]$Start) {
    $list = New-Object 'System.Collections.Generic.List[string]'
    $i = $Start
    while ($i -lt $Data.Length) {
        $j = $i
        while ($j -lt $Data.Length -and $Data[$j] -ne 0) { $j++ }
        $list.Add([System.Text.Encoding]::ASCII.GetString($Data, $i, $j - $i))
        $i = $j + 1
    }
    return ,$list
}

# ------------------------- Minimaler TFTP-Server -------------------------
function Receive-TftpAck($Sock) {
    # Rueckgabe: Blocknummer (>=0), -1 = Timeout, -2 = Fehlerpaket
    try {
        $ep = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Any, 0)
        $r = $Sock.Receive([ref]$ep)
    } catch { return -1 }
    if ($r.Length -ge 4 -and $r[1] -eq 4) { return ($r[2] * 256 + $r[3]) }
    if ($r.Length -ge 2 -and $r[1] -eq 5) { return -2 }
    return -3
}

function Send-TftpFile($ClientEp, [byte[]]$Data, $Opts) {
    $blk = 512
    $oack = New-Object 'System.Collections.Generic.List[string]'
    for ($i = 0; $i + 1 -lt $Opts.Count; $i += 2) {
        $k = $Opts[$i].ToLower()
        $v = $Opts[$i + 1]
        if ($k -eq 'blksize') {
            $b = 512
            try { $b = [int]$v } catch { $b = 512 }
            if ($b -gt 1468) { $b = 1468 }
            if ($b -lt 8) { $b = 512 }
            $blk = $b
            $oack.Add('blksize'); $oack.Add([string]$b)
        } elseif ($k -eq 'tsize') {
            $oack.Add('tsize'); $oack.Add([string]$Data.Length)
        }
    }

    $x = New-Object System.Net.Sockets.UdpClient(0)
    try {
        $x.Client.ReceiveTimeout = 2000
        $x.Connect($ClientEp)

        if ($oack.Count -gt 0) {
            $ms = New-Object System.IO.MemoryStream
            $ms.WriteByte(0); $ms.WriteByte(6)
            foreach ($s in $oack) {
                $bytes = [System.Text.Encoding]::ASCII.GetBytes($s)
                $ms.Write($bytes, 0, $bytes.Length); $ms.WriteByte(0)
            }
            $op = $ms.ToArray()
            $ok = $false
            for ($t = 0; $t -lt 5 -and -not $ok; $t++) {
                [void]$x.Send($op, $op.Length)
                while ($true) {
                    $a = Receive-TftpAck $x
                    if ($a -eq 0) { $ok = $true; break }
                    if ($a -eq -2) { return $false }
                    if ($a -eq -1) { break }
                }
            }
            if (-not $ok) { return $false }
        }

        $total = $Data.Length
        $offset = 0
        $idx = 0
        while ($true) {
            $len = [Math]::Min($blk, $total - $offset)
            $blkNo = (($idx + 1) -band 0xFFFF)
            $pkt = New-Object byte[] (4 + $len)
            $pkt[1] = 3
            $pkt[2] = [byte]($blkNo -shr 8)
            $pkt[3] = [byte]($blkNo -band 255)
            if ($len -gt 0) { [System.Buffer]::BlockCopy($Data, $offset, $pkt, 4, $len) }

            $acked = $false
            for ($t = 0; $t -lt 6 -and -not $acked; $t++) {
                [void]$x.Send($pkt, $pkt.Length)
                while ($true) {
                    $a = Receive-TftpAck $x
                    if ($a -eq $blkNo) { $acked = $true; break }
                    if ($a -eq -2) { return $false }
                    if ($a -eq -1) { break }
                }
            }
            if (-not $acked) { return $false }

            $offset += $len
            $idx++
            if (($idx % 500) -eq 0) {
                $pct = [int](100 * $offset / [Math]::Max(1, $total))
                Write-Progress -Activity 'TFTP-Upload an FRITZ!Box' -Status "$pct %" -PercentComplete $pct
            }
            if ($len -lt $blk) { break }
        }
        Write-Progress -Activity 'TFTP-Upload an FRITZ!Box' -Completed
        return $true
    } finally {
        $x.Close()
    }
}

function Start-TftpServe($Files, [int]$TimeoutSec) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $l = $null
    while (-not $l -and (Get-Date) -lt $deadline) {
        try { $l = New-Object System.Net.Sockets.UdpClient(69) }
        catch {
            Write-Warn 'UDP-Port 69 ist belegt (laeuft noch TFTPD64 o. ae.?). Neuer Versuch ...'
            Start-Sleep -Seconds 2
        }
    }
    if (-not $l) { return $false }

    try {
        Write-Info "TFTP-Server wartet auf Anfrage der FRITZ!Box (alle ~5 s) ..."
        while ((Get-Date) -lt $deadline) {
            if (-not $l.Client.Poll(500000, [System.Net.Sockets.SelectMode]::SelectRead)) { continue }
            $ep = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Any, 0)
            $d = $l.Receive([ref]$ep)
            if ($d.Length -lt 4 -or $d[1] -ne 1) { continue }   # nur Read-Requests

            $parts = Get-CStrings $d 2
            $req = ($parts[0] -split '[\\/]')[-1]
            $data = $null
            foreach ($k in $Files.Keys) { if ($k -ieq $req) { $data = $Files[$k] } }

            if ($null -eq $data) {
                Write-Warn "Angefragte Datei '$req' unbekannt - Fehlerpaket gesendet."
                $msg = [System.Text.Encoding]::ASCII.GetBytes('File not found')
                $err = New-Object byte[] (5 + $msg.Length)
                $err[1] = 5; $err[3] = 1
                [System.Buffer]::BlockCopy($msg, 0, $err, 4, $msg.Length)
                [void]$l.Send($err, $err.Length, $ep)
                continue
            }

            $opts = @($parts | Select-Object -Skip 2)
            Write-Info "'$req' angefragt von $($ep.Address) - Uebertragung ($([math]::Round($data.Length/1MB,1)) MB) ..."
            if (Send-TftpFile $ep $data $opts) { return $true }
            Write-Warn 'Uebertragung unvollstaendig, warte auf erneute Anfrage ...'
        }
        return $false
    } finally {
        $l.Close()
    }
}

# --------------------------- SSH / SCP Wrapper ---------------------------
function Get-SshOpts {
    $o = @('-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=NUL',
           '-o', 'LogLevel=ERROR', '-o', 'ConnectTimeout=10')
    if ($script:Batch) { $o += @('-o', 'BatchMode=yes') }
    return ,$o
}

function Invoke-Ssh([string]$Cmd) {
    $o = Get-SshOpts
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $out = & ssh.exe @o "root@$RouterIp" $Cmd 2>&1 | ForEach-Object { "$_" }
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    return [pscustomobject]@{ Code = $code; Out = ($out -join "`n").Trim() }
}

function Invoke-Scp([string]$Local, [string]$Remote) {
    $o = Get-SshOpts
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    # -O = klassisches SCP-Protokoll (OpenWrt-initramfs hat keinen SFTP-Server)
    $out = & scp.exe -O @o $Local "root@${RouterIp}:$Remote" 2>&1 | ForEach-Object { "$_" }
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    return [pscustomobject]@{ Code = $code; Out = ($out -join "`n").Trim() }
}

function Send-VerifiedFile([string]$Local, [string]$Remote) {
    $size = (Get-Item -LiteralPath $Local).Length
    $r = Invoke-Scp $Local $Remote
    if ($r.Code -ne 0) { throw "scp fehlgeschlagen ($Local): $($r.Out)" }
    $s = Invoke-Ssh "wc -c < $Remote"
    $remoteSize = -1
    try { $remoteSize = [long]($s.Out.Trim()) } catch { }
    if ($remoteSize -ne $size) {
        throw "Dateigroesse stimmt nicht ($Remote): lokal $size, Router $remoteSize. Abbruch, nichts wurde geflasht."
    }
    Write-Ok "$([IO.Path]::GetFileName($Local)) -> $Remote ($size Bytes, geprueft)"
}

# ------------------------------ Hauptablauf ------------------------------
$fwRuleName = 'OpenWrt-Flash-TFTP-temp'
$ipCfgDone  = $false
$dhcpWasEnabled = $false
$dadOld = $null

try {
    Write-Step '1/7 Voraussetzungen pruefen'

    foreach ($f in @($ItbPath, $SysupgradePath, $UbootPath, $EvaRambootPath)) {
        if (-not (Test-Path -LiteralPath $f -PathType Leaf)) { throw "Datei nicht gefunden: $f" }
    }
    if ([IO.Path]::GetExtension($ItbPath) -ne '.itb') { Write-Warn 'Das initramfs-Image sollte die Endung .itb haben.' }
    if ($ItbPath -notmatch 'initramfs') { Write-Warn 'Der Name der .itb-Datei enthaelt nicht "initramfs" - richtige Datei gewaehlt?' }
    if ($SysupgradePath -notmatch 'sysupgrade') { Write-Warn 'Der Name der .bin-Datei enthaelt nicht "sysupgrade" - richtige Datei gewaehlt?' }
    if ($ItbPath -match '7530-?ax|7530ax') { throw 'FRITZ!Box 7530 AX wird nicht unterstuetzt.' }

    # Python direkt ueber den festgelegten Installationspfad starten.
    $py = $PythonExePath

    if (-not (Test-Path -LiteralPath $py -PathType Leaf)) {
        throw "Python nicht gefunden: $py"
    }

    $oldPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $pythonTest = & $py -c "import sys; print('PYTHON_OK'); print('VERSION=' + sys.version.split()[0])" 2>&1 | Out-String
        $pythonTestCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $oldPreference
    }

    if ($pythonTestCode -ne 0 -or $pythonTest -notmatch 'PYTHON_OK') {
        throw "Python kann nicht gestartet werden: $py. Ausgabe: $pythonTest"
    }

    $versionLine = [regex]::Match($pythonTest, 'VERSION=([0-9]+)\.([0-9]+)')
    if (-not $versionLine.Success -or
        [int]$versionLine.Groups[1].Value -ne 3 -or
        [int]$versionLine.Groups[2].Value -lt 8) {
        throw "Python 3.8 oder neuer erforderlich. Erkannte Version: $pythonTest"
    }

    Write-Ok "Python ist lauffaehig: $py (Version $($versionLine.Groups[1].Value).$($versionLine.Groups[2].Value))."
    foreach ($t in @('ssh.exe', 'scp.exe')) {
        if (-not (Get-Command $t -ErrorAction SilentlyContinue)) {
            throw "$t nicht gefunden. Windows-Feature 'OpenSSH-Client' installieren (Einstellungen > Apps > Optionale Features)."
        }
    }

    $adapter = Get-NetAdapter -Name $AdapterName -ErrorAction SilentlyContinue
    if (-not $adapter) {
        Write-Host (Get-NetAdapter | Format-Table Name, InterfaceDescription, Status | Out-String)
        throw "Adapter '$AdapterName' nicht gefunden. Oben den richtigen Namen ablesen und oben im Skript eintragen."
    }

    # Konflikte mit anderen Adaptern (z. B. WLAN am heimischen 192.168.178.x-Netz)
    $conflicts = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceAlias -ne $AdapterName -and ($_.IPAddress -like '192.168.178.*' -or $_.IPAddress -like '192.168.1.*') }
    if ($conflicts) {
        $names = ($conflicts | ForEach-Object { "$($_.InterfaceAlias) ($($_.IPAddress))" }) -join ', '
        throw "Andere Adapter nutzen bereits 192.168.178.x bzw. 192.168.1.x: $names. Bitte WLAN/andere Netzwerkadapter vorher deaktivieren."
    }
    Write-Ok "Dateien, Python ($py), OpenSSH und Adapter '$AdapterName' sind in Ordnung."

    Write-Host ""
    Write-Host "Die AVM-Firmware wird auf der FRITZ!Box dauerhaft durch OpenWrt ersetzt." -ForegroundColor Yellow
    [void](Read-Host "Mit Enter fortfahren (Strg+C = Abbruch)")

    Write-Step '2/7 Netzwerk vorbereiten'
    $ipIf = Get-NetIPInterface -InterfaceAlias $AdapterName -AddressFamily IPv4
    $dhcpWasEnabled = ($ipIf.Dhcp -eq 'Enabled')
    $dadOld = $ipIf.DadTransmits
    $ipCfgDone = $true
    if ($dhcpWasEnabled) {
    & netsh.exe interface ip set address name="$AdapterName" static $PcIpEva 255.255.255.0 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "netsh konnte die statische IP auf '$AdapterName' nicht setzen." }
    Start-Sleep -Seconds 2
    }
    Set-NetIPInterface -InterfaceAlias $AdapterName -AddressFamily IPv4 -DadTransmits 0
    foreach ($ip in @($PcIpEva, $PcIpTftp)) {
        $exists = Get-NetIPAddress -InterfaceAlias $AdapterName -IPAddress $ip -ErrorAction SilentlyContinue
        if (-not $exists) { [void](New-NetIPAddress -InterfaceAlias $AdapterName -IPAddress $ip -PrefixLength 24) }
    }
    Write-Ok "Adapter '$AdapterName' hat jetzt $PcIpEva und $PcIpTftp (Subnetz 255.255.255.0)."

    # Firewall-Regel fuer TFTP (wird am Ende wieder entfernt)
    Get-NetFirewallRule -DisplayName $fwRuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    [void](New-NetFirewallRule -DisplayName $fwRuleName -Direction Inbound -Protocol UDP -LocalPort 69 `
        -RemoteAddress $RouterIp -Action Allow -Profile Any)

    Write-Step '3/7 Router einschalten und U-Boot in den RAM laden'
    Write-Host ""
    Write-Host "  >> Router jetzt AUSSCHALTEN (Netzteil abziehen) und mit LAN 1 verbinden." -ForegroundColor Yellow
    if ((Get-NetAdapter -Name $AdapterName).Status -eq 'Up') {
        Write-Info 'Warte, bis der Link des Adapters abfaellt (Router aus / Kabel getrennt) ...'
        if (-not (Wait-LinkState $AdapterName 'Down' 180)) { throw 'Link ist nicht abgefallen. Ist der Router wirklich ausgeschaltet?' }
    } else {
        Write-Info 'Link ist bereits down (Router aus) - gut.'
    }
    Write-Host "  >> Jetzt den Router EINSCHALTEN. Das Skript erkennt den Link automatisch." -ForegroundColor Yellow
    if (-not (Wait-LinkState $AdapterName 'Up' 300)) { throw 'Kein Link innerhalb von 5 Minuten erkannt. Kabel an LAN 1?' }
    Write-Info 'Link erkannt - starte eva_ramboot.py (wiederholt bis zum Erfolg) ...'

    $evaOk = $false
    $deadline = (Get-Date).AddSeconds(180)
    $attempt = 0
    while ((Get-Date) -lt $deadline) {
        $attempt++
        $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
        $out = & $py $EvaRambootPath --offset 0x85000000 $EvaIp $UbootPath 2>&1 | ForEach-Object { "$_" }
        $ErrorActionPreference = $old
        $text = $out -join "`n"
        if ($text -match 'MEDIA_SDRAM') {
            $evaOk = $true
            Write-Host $text -ForegroundColor DarkGray
            break
        }
        Write-Host '.' -NoNewline
        Start-Sleep -Milliseconds 400
    }
    Write-Host ''
    if (-not $evaOk) { throw "U-Boot konnte nicht geladen werden (Versuche: $attempt). Router aus/an und Skript erneut starten." }
    Write-Ok "U-Boot wurde in den RAM der FRITZ!Box geladen (Versuch $attempt)."

    Write-Step '4/7 initramfs-Image per TFTP uebertragen'
    $itbBytes = [System.IO.File]::ReadAllBytes($ItbPath)
    $files = @{}
    foreach ($n in $ServedNames) { $files[$n] = $itbBytes }
    if (-not (Start-TftpServe $files 600)) { throw 'TFTP-Uebertragung nicht abgeschlossen (Timeout nach 10 Minuten).' }
    Write-Ok 'initramfs-Image vollstaendig uebertragen. Router startet OpenWrt im RAM ...'

    Write-Step '5/7 Warten auf OpenWrt (SSH)'
    if (-not (Wait-Tcp $RouterIp 22 300)) { throw "Router unter $RouterIp nicht per SSH erreichbar (Timeout 5 Minuten)." }
    Start-Sleep -Seconds 5
    $t = Invoke-Ssh 'echo ok'
    if ($t.Out -notmatch 'ok') {
        $script:Batch = $false
        Write-Warn 'Login ohne Passwort-Abfrage nicht moeglich - falls nach einem Passwort gefragt wird: einfach Enter druecken.'
        $t = Invoke-Ssh 'echo ok'
        if ($t.Out -notmatch 'ok') { throw "SSH-Login fehlgeschlagen: $($t.Out)" }
    }
    Write-Ok 'SSH-Verbindung zu OpenWrt (initramfs) steht.'

    Write-Step '6/7 Dateien auf den Router kopieren und pruefen'
    Send-VerifiedFile $UbootPath '/tmp/uboot.bin'
    Send-VerifiedFile $SysupgradePath '/tmp/sysupgrade.bin'

    Write-Step '7/7 Flashen (nicht unterbrechen, Router nicht vom Strom trennen!)'
    $flashCmd = 'mtd write /tmp/uboot.bin uboot0 && mtd write /tmp/uboot.bin uboot1 && ' +
                'ubirmvol /dev/ubi0 --name=avm_filesys_0 && ubirmvol /dev/ubi0 --name=avm_filesys_1 && ' +
                'echo FLASH_STEP_OK && sysupgrade -n /tmp/sysupgrade.bin'
    $f = Invoke-Ssh $flashCmd
    Write-Host $f.Out -ForegroundColor DarkGray
    if ($f.Out -notmatch 'FLASH_STEP_OK') {
        throw 'Bootloader schreiben / AVM-Partitionen loeschen ist fehlgeschlagen (Ausgabe oben). sysupgrade wurde NICHT gestartet.'
    }
    Write-Ok 'sysupgrade gestartet - Router schreibt OpenWrt und startet neu (dauert ca. 2-4 Minuten).'

    Write-Info 'Warte auf Neustart ...'
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ((Test-Tcp $RouterIp 22 800) -and $sw.Elapsed.TotalSeconds -lt 90) { Start-Sleep -Seconds 1 }
    if (-not (Wait-Tcp $RouterIp 22 420)) { throw 'Nach dem Neustart ist der Router nicht per SSH erreichbar. Spaeter manuell pruefen: http://192.168.1.1/' }

    Write-Host ''
    Write-Host 'FERTIG: OpenWrt laeuft auf der FRITZ!Box.' -ForegroundColor Green
    Write-Host "  Weboberflaeche: http://$RouterIp/   (Benutzer root, Passwort leer)"
    Write-Host '  Bitte direkt ein Root-Passwort setzen (LuCI: System > Administration).'
}
catch {
    Write-Host ''
    Write-Host "FEHLER: $($_.Exception.Message)" -ForegroundColor Red
    $global:LASTEXITCODE = 1
}
finally {
    Write-Progress -Activity 'TFTP-Upload an FRITZ!Box' -Completed
    Write-Host ''
    Write-Info 'Raeume auf (IP-Adressen, Firewall-Regel) ...'
    Get-NetFirewallRule -DisplayName $fwRuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
    if ($ipCfgDone) {
        foreach ($ip in @($PcIpEva, $PcIpTftp)) {
            Remove-NetIPAddress -InterfaceAlias $AdapterName -IPAddress $ip -Confirm:$false -ErrorAction SilentlyContinue
        }
        if ($null -ne $dadOld) {
            Set-NetIPInterface -InterfaceAlias $AdapterName -AddressFamily IPv4 -DadTransmits $dadOld -ErrorAction SilentlyContinue
        }
        if ($dhcpWasEnabled) {
            Set-NetIPInterface -InterfaceAlias $AdapterName -AddressFamily IPv4 -Dhcp Enabled -ErrorAction SilentlyContinue
        }
    }
}