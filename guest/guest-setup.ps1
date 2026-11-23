<#
.SYNOPSIS
    Symbiont V6.0 Guesthouse - Windows 11 LTSC Vendégoldali Konfigurációs Szkript (HIBRID & AUDITÁLT)
.DESCRIPTION
    1. NT Memóriavezérlő, Energiagazdálkodás, Boot-házirendek és Guesthouse ügynök letiltása Zero-Network módban.
    2. In-Kernel ZRAM blokkmeghajtók ütközésmentes felderítése és rögzítése (P:, Q:, opcionálisan R:, S:).
    3. VirtIO-Win (viostor/viosock/viofs) és WinFsp csendes telepítése (qcow2/AHCI -> raw/VirtIO konverzió előkészítése), valamint 6 csatolási szabály.
    4. Fail-closed NTFS Directory Junctionök kiépítése és a C:\ kötet védelme.
    5. DWM VRAM-diéta (~350 MB), fekete háttér és DXGI Flip Model kényszerítés.
    6. GuesthouseDisplay UMDF IddCx driver ellenőrzése/telepítése (XORCURSORSUPPORTLEVEL=0) és Photoshop 30-bit GPU profil.
    7. Folyamat-szintű Per-Monitor V2 DPI, SymbiontGuestCore helyi telepítése (C:\Program Files\Symbiont, korlátlan futásidővel) és CCD védelem.
.NOTES
    Futtatás kizárólag emelt szintű (Rendszergazdai) PowerShell ablakból!
#>

$ErrorActionPreference = "Stop"

Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host " SYMBIONT V6 GUESTHOUSE - WINDOWS 11 LTSC AUTOMATIZÁLT SETUP     " -ForegroundColor Cyan
Write-Host "==================================================================" -ForegroundColor Cyan

$currentPrincipal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $currentPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Error "A konfiguráció végrehajtásához Rendszergazdai PowerShell szükséges!"
    exit 1
}

$script:SetupRoots = @($PSScriptRoot, "W:\SymbiontSetup", "C:\SymbiontSetup", "D:\", "E:\", "F:\", "G:\") | Where-Object { $_ -and (Test-Path $_) } | Select-Object -Unique

# ==============================================================================
# 1. NT RENDSZER, MEMÓRIA, BOOT SZINKRONIZÁCIÓ ÉS GUESTHOUSE ÜGYNÖK TILTÁSA
# ==============================================================================
Write-Host "`n[1/7] NT Memória, Paging és Boot Házirendek Beállítása..." -ForegroundColor Yellow

New-Item -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\CurrentVersion\Winlogon" -Force | Out-Null
Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\CurrentVersion\Winlogon" -Name "SyncForegroundPolicy" -Value 1 -Type DWord

New-Item -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System" -Force | Out-Null
Set-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System" -Name "EnableLinkedConnections" -Value 1 -Type DWord

Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management" -Name "DisablePagingExecutive" -Value 0 -Type DWord
Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management" -Name "LargeSystemCache" -Value 0 -Type DWord

Disable-MMAgent -MemoryCompression -ErrorAction SilentlyContinue

powercfg /hibernate on
powercfg /h /type reduced

New-Item -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power" -Force | Out-Null
Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power" -Name "HiberbootEnabled" -Value 0 -Type DWord

# Vendégoldali önálló alvás/kijelző-kikapcsolás tiltása (kizárólag a Host QMP életciklus-démon vezérli az S3/S4 állapotokat)
powercfg /change monitor-timeout-ac 0
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0

powercfg -setacvalueindex SCHEME_CURRENT SUB_PROCESSOR CPMINCORES 100
powercfg -setactive SCHEME_CURRENT

New-Item -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Force | Out-Null
Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Name "NoAutoRebootWithLoggedOnUsers" -Value 1 -Type DWord

# Guesthouse automata telepítő által létrehozott felesleges háttér-ügynök letiltása (Zero-Network AF_VSOCK módban tétlen)
Get-ScheduledTask -ErrorAction SilentlyContinue |
    Where-Object { $_.TaskName -like "Guesthouse*" } |
    Disable-ScheduledTask -ErrorAction SilentlyContinue | Out-Null

# Automatikus interaktív Session 1 bejelentkezés (csak megadott jelszó esetén, hogy ne akadjon el bejelentkezési hibán)
$winlogonKey = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
$fullUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$userParts = $fullUser.Split('\', 2)
$logonDomain = if ($userParts.Count -eq 2) { $userParts[0] } else { $env:COMPUTERNAME }
$logonUser   = if ($userParts.Count -eq 2) { $userParts[1] } else { $userParts[0] }
Set-ItemProperty -Path $winlogonKey -Name "DefaultUserName"   -Value $logonUser   -Type String
Set-ItemProperty -Path $winlogonKey -Name "DefaultDomainName" -Value $logonDomain -Type String
if ($env:SYM_WIN_PASS) {
    Set-ItemProperty -Path $winlogonKey -Name "AutoAdminLogon"  -Value "1"               -Type String
    Set-ItemProperty -Path $winlogonKey -Name "DefaultPassword" -Value $env:SYM_WIN_PASS -Type String
} else {
    Write-Warning "A SYM_WIN_PASS környezeti változó nincs megadva; az AutoAdminLogon nem lett erőltetve (üres jelszó esetén állítsd be kézzel vagy add meg a SYM_WIN_PASS-t)."
}

New-Item -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization" -Force | Out-Null
Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization" -Name "NoLockScreen" -Value 1 -Type DWord
powercfg -setacvalueindex SCHEME_CURRENT SUB_NONE CONSOLELOCK 0
powercfg -setactive SCHEME_CURRENT

# ==============================================================================
# 2. IN-KERNEL ZRAM BLOKK ESZKÖZÖK CSATOLÁSA ÉS BOOT INIT KIÉPÍTÉSE
# ==============================================================================
Write-Host "`n[2/7] Symbiont Boot Init Szkript Kiépítése..." -ForegroundColor Yellow

$initScript = "C:\Windows\System32\symbiont-boot-init.ps1"
$initLines = @(
    '$zramMappings = @{ "PAGEFILE"="P"; "SCRATCH"="Q"; "FONTCACHE"="R"; "EXTRA"="S" }',
    'Get-Disk | Where-Object { $_.IsOffline } | Set-Disk -IsOffline $false -ErrorAction SilentlyContinue',
    '$zramVols = @(Get-CimInstance -ClassName Win32_Volume | Where-Object { $_.Label -and $zramMappings.ContainsKey($_.Label) })',
    'foreach ($vol in $zramVols) {',
    '    $targetLetter = "$($zramMappings[$vol.Label]):"',
    '    if ($vol.DriveLetter -ne $targetLetter) { Set-CimInstance -InputObject $vol -Property @{ DriveLetter = $targetLetter } -ErrorAction SilentlyContinue }',
    '}',
    'if (Test-Path "P:\") { New-Item -ItemType Directory -Path "P:\Temp" -Force | Out-Null }',
    'if (Test-Path "Q:\") { New-Item -ItemType Directory -Path "Q:\PhotoshopScratch" -Force | Out-Null }',
    'if (Test-Path "R:\") { New-Item -ItemType Directory -Path "R:\FontCache", "R:\ThumbCache" -Force | Out-Null }',
    'if (Test-Path "S:\") { New-Item -ItemType Directory -Path "S:\Temp" -Force | Out-Null }',
    'if (Test-Path "Z:\") {',
    '    foreach ($dir in @("Desktop", "Documents", "Downloads", "Exports")) {',
    '        if (-not (Test-Path "Z:\$dir")) { New-Item -ItemType Directory -Path "Z:\$dir" -Force | Out-Null }',
    '    }',
    '}',
    'function Move-ToJunction {',
    '    param([string]$LinkPath, [string]$TargetRoot)',
    '    if (-not (Test-Path $TargetRoot)) { return }',
    '    if (Test-Path $LinkPath) {',
    '        $item = Get-Item $LinkPath -Force',
    '        if (-not ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {',
    '            $hasFiles = @(Get-ChildItem -Path $LinkPath -Force -ErrorAction SilentlyContinue).Count -gt 0',
    '            if ($hasFiles) {',
    '                & robocopy.exe $LinkPath $TargetRoot /E /COPY:DAT /MOVE /R:2 /W:1 /NFL /NDL /NJH /NJS /NC /NS | Out-Null',
    '                if ($LASTEXITCODE -ge 8) {',
    '                    Write-Warning "Robocopy hiba ($LASTEXITCODE) a $LinkPath -> $TargetRoot áthelyezésnél; a forrás megőrizve."',
    '                    return',
    '                }',
    '            }',
    '            if (Test-Path $LinkPath) {',
    '                $rem = @(Get-ChildItem -Path $LinkPath -Force -ErrorAction SilentlyContinue).Count',
    '                if ($rem -eq 0) {',
    '                    Remove-Item -Path $LinkPath -Force',
    '                } else {',
    '                    Write-Warning "A $LinkPath nem üres ($rem elem maradt), junction kihagyva."',
    '                    return',
    '                }',
    '            }',
    '        }',
    '    }',
    '    if (-not (Test-Path $LinkPath)) { cmd /c "mklink /J `"$LinkPath`" `"$TargetRoot`"" | Out-Null }',
    '}',
    'Move-ToJunction -LinkPath "C:\Program Files\Adobe" -TargetRoot "W:\"',
    'Move-ToJunction -LinkPath "C:\ProgramData\Adobe" -TargetRoot "U:\"',
    '$ccDesktopCommon = "C:\Program Files (x86)\Common Files\Adobe\Adobe Desktop Common"',
    'if (Test-Path $ccDesktopCommon) {',
    '    $ccItem = Get-Item $ccDesktopCommon -Force',
    '    if ($ccItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {',
    '        Remove-Item -Path $ccDesktopCommon -Force',
    '        New-Item -ItemType Directory -Path $ccDesktopCommon -Force | Out-Null',
    '    }',
    '}'
)
Set-Content -Path $initScript -Value ($initLines -join "`r`n") -Encoding UTF8

& "C:\Windows\System32\symbiont-boot-init.ps1"

if (Test-Path "P:\") {
    Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management" -Name "AutomaticManagedPagefile" -Value 0 -Type DWord
    Get-CimInstance -ClassName Win32_PageFileSetting -ErrorAction SilentlyContinue | Remove-CimInstance -ErrorAction SilentlyContinue
    Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management" -Name "PagingFiles" -Value @("P:\pagefile.sys 8192 8192") -Type MultiString
}

$tempTarget = if (Test-Path "S:\") { "S:\Temp" } elseif (Test-Path "P:\") { "P:\Temp" } else { $null }
if ($tempTarget) {
    New-Item -ItemType Directory -Path $tempTarget -Force | Out-Null
    [Environment]::SetEnvironmentVariable("TEMP", $tempTarget, "Machine")
    [Environment]::SetEnvironmentVariable("TMP", $tempTarget, "Machine")
    [Environment]::SetEnvironmentVariable("TEMP", $tempTarget, "User")
    [Environment]::SetEnvironmentVariable("TMP", $tempTarget, "User")
}

# ==============================================================================
# 3. VIRTIO-WIN / WINFSP TELEPÍTÉS (RAW KONVERZIÓ ELŐKÉSZÍTÉS) ÉS 6 CSATOLÁS
# ==============================================================================
Write-Host "`n[3/7] VirtIO-Win, WinFsp és 6 VirtIO-FS Csatolás Konfigurálása..." -ForegroundColor Yellow

$installerSearchRoots = $script:SetupRoots

if (-not (Test-Path "C:\Program Files\Virtio-Win\VioFS\virtiofs.exe")) {
    $virtioMsi = $installerSearchRoots | ForEach-Object {
        Get-ChildItem -Path $_ -Filter "virtio-win-gt-x64.msi" -Recurse -ErrorAction SilentlyContinue
    } | Select-Object -First 1
    if ($virtioMsi) {
        Write-Host "  -> VirtIO-Win telepítése (viostor, viosock, viofs, balloon): $($virtioMsi.FullName)"
        $p = Start-Process -FilePath "msiexec.exe" -ArgumentList "/i `"$($virtioMsi.FullName)`" /qn /norestart ADDLOCAL=ALL" -Wait -PassThru
        if ($p.ExitCode -ne 0 -and $p.ExitCode -ne 3010) {
            Write-Error "VirtIO-Win telepítés sikertelen (kód: $($p.ExitCode))"
            exit 1
        }
    }
}

# viostor Boot-Start (Start=0) kikényszerítése a qcow2/AHCI -> raw/virtio-blk-pci átállás előtt (INACCESSIBLE_BOOT_DEVICE ellen)
$viostorSvcKey = "HKLM:\SYSTEM\CurrentControlSet\Services\viostor"
if (Test-Path $viostorSvcKey) {
    Set-ItemProperty -Path $viostorSvcKey -Name "Start" -Value 0 -Type DWord
}

$launchctl = @(
    "C:\Program Files (x86)\WinFsp\bin\launchctl-x64.exe",
    "C:\Program Files\WinFsp\bin\launchctl-x64.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $launchctl) {
    $winfspMsi = $installerSearchRoots | ForEach-Object {
        Get-ChildItem -Path $_ -Filter "winfsp-*.msi" -Recurse -ErrorAction SilentlyContinue
    } | Select-Object -First 1
    if ($winfspMsi) {
        Write-Host "  [OK] WinFsp telepítése: $($winfspMsi.FullName)"
        $p = Start-Process -FilePath "msiexec.exe" -ArgumentList "/i `"$($winfspMsi.FullName)`" /qn /norestart" -Wait -PassThru
        if ($p.ExitCode -ne 0 -and $p.ExitCode -ne 3010) {
            Write-Error "WinFsp telepítés sikertelen (kód: $($p.ExitCode))"
            exit 1
        }
        $launchctl = @(
            "C:\Program Files (x86)\WinFsp\bin\launchctl-x64.exe",
            "C:\Program Files\WinFsp\bin\launchctl-x64.exe"
        ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    }
}

if (-not $launchctl) {
    Write-Error "WinFsp (launchctl-x64.exe) nem található! Telepítsd a WinFsp MSI csomagot."
    exit 1
}

if (Get-Service -Name "VirtioFsSvc" -ErrorAction SilentlyContinue) {
    Stop-Service -Name "VirtioFsSvc" -Force -ErrorAction SilentlyContinue
    Set-Service -Name "VirtioFsSvc" -StartupType Disabled
}

$viofsExe = "C:\Program Files\Virtio-Win\VioFS\virtiofs.exe"

$winfspClasses = @(
    @{ Class = "VirtioFsCached";  KeepCache = 1 },
    @{ Class = "VirtioFsNoCache"; KeepCache = 0 }
)
foreach ($cls in $winfspClasses) {
    $regPath = "HKLM:\SOFTWARE\WinFsp\Services\$($cls.Class)"
    New-Item -Path $regPath -Force | Out-Null
    Set-ItemProperty -Path $regPath -Name "Executable"        -Value $viofsExe -Type String
    Set-ItemProperty -Path $regPath -Name "CommandLine"       -Value "-t %1 -m %2" -Type String
    Set-ItemProperty -Path $regPath -Name "FileInfoTimeout"   -Value 0 -Type DWord
    Set-ItemProperty -Path $regPath -Name "DirInfoTimeout"    -Value 0 -Type DWord
    Set-ItemProperty -Path $regPath -Name "VolumeInfoTimeout" -Value 0 -Type DWord
    Set-ItemProperty -Path $regPath -Name "KeepFileCache"     -Value $cls.KeepCache -Type DWord
    Set-ItemProperty -Path $regPath -Name "Security"          -Value "D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;WD)" -Type String
}

$virtioMounts = @(
    @{ Tag = "win_static";        Drive = "U:"; Class = "VirtioFsCached" },
    @{ Tag = "creative_assets";   Drive = "V:"; Class = "VirtioFsCached" },
    @{ Tag = "win_apps";          Drive = "W:"; Class = "VirtioFsCached" },
    @{ Tag = "adobe_scratch";     Drive = "X:"; Class = "VirtioFsCached" },
    @{ Tag = "render_cache";      Drive = "Y:"; Class = "VirtioFsNoCache" },
    @{ Tag = "creative_projects"; Drive = "Z:"; Class = "VirtioFsNoCache" }
)

Set-Service -Name "WinFsp.Launcher" -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service -Name "WinFsp.Launcher" -ErrorAction SilentlyContinue
$mountCmds = @()
foreach ($m in $virtioMounts) {
    $svcName = "VirtioFs_$($m.Tag)"
    if (Get-Service -Name $svcName -ErrorAction SilentlyContinue) {
        Stop-Service -Name $svcName -Force -ErrorAction SilentlyContinue
        sc.exe delete $svcName | Out-Null
    }
    if (-not (Test-Path "$($m.Drive)\")) {
        & $launchctl start $m.Class $m.Tag $m.Tag $m.Drive 2>$null | Out-Null
    }
    $mountCmds += "if not exist $($m.Drive)\ `"$launchctl`" start $($m.Class) $($m.Tag) $($m.Tag) $($m.Drive)"
}

$bootScript = "C:\Windows\System32\symbiont-mount-virtiofs.cmd"
$bootLines = @(
    "@echo off",
    "sc.exe start WinFsp.Launcher >nul 2>&1",
    "set /a _tries=0",
    ":wait_launcher",
    "sc.exe query WinFsp.Launcher | findstr /C:`"RUNNING`" >nul 2>&1 && goto do_mount",
    "set /a _tries+=1",
    "if %_tries% GEQ 30 goto do_mount",
    "timeout /t 1 /nobreak >nul",
    "goto wait_launcher",
    ":do_mount"
) + $mountCmds + @(
    "set /a _wtries=0",
    ":wait_drives",
    "if exist U:\ if exist V:\ if exist W:\ if exist X:\ if exist Y:\ if exist Z:\ goto run_init",
    "set /a _wtries+=1",
    "if %_wtries% GEQ 15 goto run_init",
    "timeout /t 1 /nobreak >nul",
    "goto wait_drives",
    ":run_init",
    "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"C:\Windows\System32\symbiont-boot-init.ps1`""
)
Set-Content -Path $bootScript -Value ($bootLines -join "`r`n") -Encoding ASCII

$daemonTaskSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

$fsAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$bootScript`""
$fsTrigger = New-ScheduledTaskTrigger -AtStartup
$fsPrincipal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName "SymbiontVirtioFsMount" -Action $fsAction -Trigger $fsTrigger -Principal $fsPrincipal -Settings $daemonTaskSettings -Force | Out-Null

for ($i = 0; $i -lt 30; $i++) {
    if ((Test-Path "U:\") -and (Test-Path "V:\") -and (Test-Path "W:\") -and (Test-Path "X:\") -and (Test-Path "Y:\") -and (Test-Path "Z:\")) { break }
    Start-Sleep -Milliseconds 200
}

# ==============================================================================
# 4. LEVÁLASZTOTT DIRECTORY JUNCTIONÖK ÉS C:\ TÁROLÓVÉDELEM
# ==============================================================================
Write-Host "`n[4/7] Directory Junctionök és User Shell Mappák Átirányítása..." -ForegroundColor Yellow

& "C:\Windows\System32\symbiont-boot-init.ps1"

if (Test-Path "Z:\") {
    $userShellFolders = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
    Set-ItemProperty -Path $userShellFolders -Name "Desktop"  -Value "Z:\Desktop"
    Set-ItemProperty -Path $userShellFolders -Name "Personal" -Value "Z:\Documents"
    Set-ItemProperty -Path $userShellFolders -Name "{374DE290-123F-4565-9164-39C4925E467B}" -Value "Z:\Downloads"
}

# ==============================================================================
# 5. DWM VRAM-DIÉTA (~350 MB), SZÍNMANDÁTUM ÉS DIRECTX FLIP MODEL
# ==============================================================================
Write-Host "`n[5/7] DWM VRAM-Diéta (~350 MB) és Színkezelés Érvényesítése..." -ForegroundColor Yellow

$personalizePath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
Set-ItemProperty -Path $personalizePath -Name "EnableTransparency" -Value 0 -Type DWord
Set-ItemProperty -Path $personalizePath -Name "ColorPrevalence" -Value 0 -Type DWord

$explorerAdvanced = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"
Set-ItemProperty -Path $explorerAdvanced -Name "AlwaysHibernateThumbnails" -Value 0 -Type DWord

Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "Wallpaper" -Value ""
Set-ItemProperty -Path "HKCU:\Control Panel\Colors"  -Name "Background" -Value "0 0 0"

New-Item -Path "HKLM:\SOFTWARE\Microsoft\Direct3D" -Force | Out-Null
Set-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Direct3D" -Name "SwapEffectUpgradeEnable" -Value 1 -Type DWord

New-Item -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\VideoSettings" -Force | Out-Null
Set-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\VideoSettings" -Name "AutoColorManagementEnabled" -Value 0 -Type DWord

# ==============================================================================
# 6. GUESTHOUSEDISPLAY UMDF DRIVER & PHOTOSHOP 30-BIT GPU PROFIL
# ==============================================================================
Write-Host "`n[6/7] GuesthouseDisplay Driver és Adobe 30-bit GPU Paraméterek Konfigurálása..." -ForegroundColor Yellow

$ghDispReg = "HKLM:\SOFTWARE\Guesthouse\Display"
New-Item -Path $ghDispReg -Force | Out-Null
Set-ItemProperty -Path $ghDispReg -Name "SDR10BIT" -Value 1 -Type DWord
Set-ItemProperty -Path $ghDispReg -Name "HARDWARECURSOR" -Value 1 -Type DWord
# IDDCX_XOR_CURSOR_SUPPORT_NONE = 0 (különben a CursorExporter.cpp eldobja a monokróm/szöveg kurzorokat)
Set-ItemProperty -Path $ghDispReg -Name "XORCURSORSUPPORTLEVEL" -Value 0 -Type DWord
Set-ItemProperty -Path $ghDispReg -Name "EDIDPROFILE" -Value "modern" -Type String

$setupDir = $script:SetupRoots | Where-Object { Test-Path "$_\GuesthouseDisplay.inf" } | Select-Object -First 1
$infPath  = if ($setupDir) { "$setupDir\GuesthouseDisplay.inf" } else { "" }

if ($setupDir) {
    Get-ChildItem -Path $setupDir -Filter "*.cer" -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
        Import-Certificate -FilePath $_.FullName -CertStoreLocation "Cert:\LocalMachine\TrustedPublisher" | Out-Null
        Import-Certificate -FilePath $_.FullName -CertStoreLocation "Cert:\LocalMachine\Root" | Out-Null
        Write-Host "  -> Driver tanúsítvány importálva: $($_.Name)"
    }
}

if ($infPath -and (Test-Path $infPath)) {
    $existingDev = Get-PnpDevice -ErrorAction SilentlyContinue | Where-Object { $_.HardwareID -contains "Root\GuesthouseDisplay" }
    if (-not $existingDev) {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class DevNodeInstaller {
    [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    public static extern IntPtr SetupDiCreateDeviceInfoList(ref Guid ClassGuid, IntPtr hwndParent);
    [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    public static extern bool SetupDiCreateDeviceInfoW(IntPtr DeviceInfoSet, string DeviceName, ref Guid ClassGuid, string DeviceDescription, IntPtr hwndParent, uint CreationFlags, byte[] DeviceInfoData);
    [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    public static extern bool SetupDiSetDeviceRegistryPropertyW(IntPtr DeviceInfoSet, byte[] DeviceInfoData, uint Property, byte[] PropertyBuffer, uint PropertyBufferSize);
    [DllImport("setupapi.dll", SetLastError=true)]
    public static extern bool SetupDiCallClassInstaller(uint InstallFunction, IntPtr DeviceInfoSet, byte[] DeviceInfoData);
    [DllImport("setupapi.dll", SetLastError=true)]
    public static extern bool SetupDiDestroyDeviceInfoList(IntPtr DeviceInfoSet);
    public static void CreateRootDevice(string hwId) {
        Guid displayGuid = new Guid("4D36E968-E325-11CE-BFC1-08002BE10318");
        IntPtr infoSet = SetupDiCreateDeviceInfoList(ref displayGuid, IntPtr.Zero);
        byte[] devData = new byte[32];
        BitConverter.GetBytes(32).CopyTo(devData, 0);
        if (SetupDiCreateDeviceInfoW(infoSet, "GuesthouseDisplay", ref displayGuid, "Guesthouse Display", IntPtr.Zero, 1, devData)) {
            byte[] hwBytes = System.Text.Encoding.Unicode.GetBytes(hwId + "\0\0");
            SetupDiSetDeviceRegistryPropertyW(infoSet, devData, 1, hwBytes, (uint)hwBytes.Length);
            SetupDiCallClassInstaller(0x19, infoSet, devData);
        }
        SetupDiDestroyDeviceInfoList(infoSet);
    }
}
"@
        [DevNodeInstaller]::CreateRootDevice("Root\GuesthouseDisplay")
    }

    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $pnpOut = pnputil /add-driver $infPath /install 2>&1
    $pnpExit = $LASTEXITCODE
    $ErrorActionPreference = $prevEap

    if ($pnpExit -notin @(0, 259, 3010)) {
        Write-Error "A GuesthouseDisplay driver telepítése meghiúsult (kód: $pnpExit): $pnpOut"
        exit 1
    }
    pnputil /scan-devices | Out-Null
    Write-Host "  -> GuesthouseDisplay UMDF driver telepítve (kód: $pnpExit)."
}

$psSettingsPath = "HKCU:\Software\Adobe\Photoshop"
if (Test-Path $psSettingsPath) {
    Get-ChildItem $psSettingsPath | ForEach-Object {
        $verPath = $_.PSPath
        Set-ItemProperty -Path $verPath -Name "UseGraphicsProcessor" -Value 1 -Type DWord -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $verPath -Name "DisplayMode" -Value 2 -Type DWord -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $verPath -Name "BitDepth30" -Value 1 -Type DWord -ErrorAction SilentlyContinue
    }
}

# Vendég NVIDIA driver branch ellenőrzés (Guesthouse 617-es branch: 32.0.16.17xx)
$nvDisp = Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | Where-Object { $_.Name -like "*NVIDIA*" } | Select-Object -First 1
if ($nvDisp -and $nvDisp.DriverVersion -and ($nvDisp.DriverVersion -notmatch '^32\.0\.16\.17')) {
    Write-Warning "NVIDIA vendég driver verzió ($($nvDisp.DriverVersion)) nem a 617-es branch (32.0.16.17xx) — a guesthouse-daemon elutasíthatja az indulást!"
}

# ==============================================================================
# 7. DINAMIKUS MONITOR HOTPLUG, PER-MONITOR V2 DPI ÉS CCD VÉDELEM
# ==============================================================================
Write-Host "`n[7/7] Dinamikus Monitor Hotplug és CCD Registry Hangolása..." -ForegroundColor Yellow

$graphicsKey = "HKLM:\SYSTEM\CurrentControlSet\Control\GraphicsDrivers"
New-Item -Path $graphicsKey -Force | Out-Null
Set-ItemProperty -Path $graphicsKey -Name "SmoothTransitions" -Value 1 -Type DWord
Set-ItemProperty -Path $graphicsKey -Name "DisableMonitorEnumerationStall" -Value 1 -Type DWord
Set-ItemProperty -Path $graphicsKey -Name "NoFadeSysColors" -Value 1 -Type DWord

$ifeoBase = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options"
foreach ($exeName in @("Photoshop.exe", "Illustrator.exe", "InDesign.exe", "AfterFX.exe", "Adobe Premiere Pro.exe", "Lightroom.exe", "Adobe Media Encoder.exe", "SymbiontGuestCore.exe")) {
    $appIfKey = "$ifeoBase\$exeName"
    New-Item -Path $appIfKey -Force | Out-Null
    Set-ItemProperty -Path $appIfKey -Name "DpiAwareness" -Value 2 -Type DWord
}

$taskName = "SymbiontGuestCore"
$srcExe = $script:SetupRoots | ForEach-Object { Join-Path $_ "SymbiontGuestCore.exe" } | Where-Object { Test-Path $_ } | Select-Object -First 1
$localSymbiontDir = "C:\Program Files\Symbiont"
$exePath = "$localSymbiontDir\SymbiontGuestCore.exe"

if ($srcExe) {
    New-Item -ItemType Directory -Path $localSymbiontDir -Force | Out-Null
    Copy-Item -Path $srcExe -Destination $exePath -Force
}

if (Test-Path $exePath) {
    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute $exePath
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Highest
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $daemonTaskSettings -Force | Out-Null
    Write-Host "  -> SymbiontGuestCore ütemezett feladat regisztrálva ($exePath, $currentUser, Interactive Session 1, Highest, korlátlan futásidő)."
}

$ccdConfigKey = "HKLM:\SYSTEM\CurrentControlSet\Control\GraphicsDrivers\Configuration"
New-Item -Path $ccdConfigKey -Force | Out-Null
Set-ItemProperty -Path $ccdConfigKey -Name "SetTopologyMode" -Value 2 -Type DWord

Write-Host "`n==================================================================" -ForegroundColor Green
Write-Host " A WINDOWS 11 VENDÉG KONFIGURÁCIÓ HIBA NÉLKÜL BEFEJEZŐDÖTT!     " -ForegroundColor Green
Write-Host " Hibrid telepítés esetén állítsd le a VM-et, futtasd a hoston a  " -ForegroundColor Green
Write-Host " qemu-img convert (qcow2 -> raw) + vars.fd másolást, majd indítsd " -ForegroundColor Green
Write-Host " a symbiont-vm.service szolgáltatást.                             " -ForegroundColor Green
Write-Host "==================================================================" -ForegroundColor Green
