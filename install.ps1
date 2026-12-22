# micro-cc's bash_ tool needs a POSIX shell, so on Windows this installs inside WSL, setting WSL up first if needed.
# MICROCC_WSL_INSTALL=1 sets WSL up without asking, =0 never does.
# Never a bare `exit`: under `irm | iex` it closes the user's window and takes the error with it.
$Raw = "https://raw.githubusercontent.com/GSequist/microcc/main/install.sh"

# First usable non-Docker distro, or $null. wsl.exe prints UTF-16, hence the encoding swap.
function Get-Distro {
    if (-not (Get-Command wsl -ErrorAction SilentlyContinue)) { return $null }
    $enc = [Console]::OutputEncoding
    [Console]::OutputEncoding = [Text.Encoding]::Unicode
    try { $names = wsl -l -q 2>$null; $ok = ($LASTEXITCODE -eq 0) } finally { [Console]::OutputEncoding = $enc }
    if (-not $ok) { return $null }
    foreach ($n in $names) {
        $n = "$n".Trim()
        if (-not $n -or $n -match '^docker-desktop') { continue }
        wsl -d $n -e true 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return $n }
    }
    return $null
}

function Install-Wsl {
    if ($env:MICROCC_WSL_INSTALL -eq "0") { return $false }
    if ($env:MICROCC_WSL_INSTALL -ne "1") {
        $a = Read-Host "micro-cc runs inside WSL (Linux on Windows), which isn't set up here. Install it now? Needs admin rights and may need a reboot [y/N]"
        if ($a -notmatch '^[yY]') { return $false }
    }
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if ($admin) { wsl --install -d Ubuntu --no-launch | Out-Host; $code = $LASTEXITCODE }
    else { $code = (Start-Process powershell -Verb RunAs -Wait -PassThru -ArgumentList "-NoProfile", "-Command", "wsl --install -d Ubuntu --no-launch").ExitCode }
    Write-Host "wsl --install exited with code $code"
    $script:installCode = $code
    return $true
}

# A fresh Ubuntu would stop to ask for a username on first launch; create one and make it the default.
function Initialize-Ubuntu {
    wsl -d Ubuntu -u root -e true 2>$null | Out-Host
    if ($LASTEXITCODE -ne 0) { return $false }
    $u = ($env:USERNAME.ToLower() -replace '[^a-z0-9_]', '')
    if (-not $u) { $u = "user" } elseif ($u -match '^\d') { $u = "u$u" }
    wsl -d Ubuntu -u root -e sh -c "id -u $u >/dev/null 2>&1 || useradd -m -s /bin/bash $u; printf '[user]\ndefault=$u\n' > /etc/wsl.conf" | Out-Host
    wsl --terminate Ubuntu | Out-Host
    return $true
}

$distro = Get-Distro
if (-not $distro) {
    if (-not (Install-Wsl)) {
        Write-Host "WSL is required. Run 'wsl --install' in an admin PowerShell, reboot, then run this again."
        if ($PSCommandPath) { exit 1 }; return
    }
    if (-not (Initialize-Ubuntu)) {
        if ($script:installCode -ne 0) {
            Write-Host "WSL setup failed (code $($script:installCode)). Update Windows, make sure virtualization is on in the BIOS, or see https://aka.ms/wsl, then run this again."
        } else {
            Write-Host "Not finished yet: restart Windows, then run this command again to install Ubuntu and micro-cc."
        }
        if ($PSCommandPath) { exit 1 }; return
    }
    $distro = "Ubuntu"
}

wsl -d $distro -u root -e sh -c "command -v curl >/dev/null || (apt-get update -qq && apt-get install -y -qq curl ca-certificates)"
if ($env:MICROCC_INSTALL_SPEC) {  # tests: install a local checkout with its own install.sh, not PyPI via GitHub
    $src = (wsl -d $distro -e wslpath -u $env:MICROCC_INSTALL_SPEC | Out-String).Trim()
    wsl -d $distro -e sh -c "MICROCC_FROM_WINDOWS=1 MICROCC_INSTALL_SPEC=$src sh $src/install.sh"
} else {
    wsl -d $distro -e sh -c "curl -fsSL $Raw | MICROCC_FROM_WINDOWS=1 sh"
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "Install failed inside WSL (see output above)."
    if ($PSCommandPath) { exit 1 }; return
}
# `microcc` straight from PowerShell/cmd: a microcc.cmd on the user PATH. Non-fatal; an older package lacks it and
# micro-cc retries on its next launch anyway.
# No embedded double quotes: Windows PowerShell 5.1 passes them to native commands unescaped.
$py = (wsl -d $distro -e sh -c 'export PATH=$HOME/.local/bin:$PATH; echo $(uv tool dir)/micro-cc/bin/python' | Out-String).Trim()
$launcher = (wsl -d $distro -e $py -c 'from micro_cc.utils.projects_ import install_windows_launcher as f; print(f())' 2>$null | Out-String).Trim()
if ($LASTEXITCODE -eq 0 -and $launcher -match '^(installed|up to date)') {
    Write-Host "Windows launcher: $launcher"
    Write-Host "Open a new PowerShell window and run: microcc   (in the folder you want to work in, or: microcc C:\path\to\folder)"
} else {
    Write-Host "Start it with: wsl -d $distro microcc /path/to/project"
}
$global:LASTEXITCODE = 0
