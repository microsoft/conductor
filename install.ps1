# Conductor installer for Windows (PowerShell)
# Usage: irm https://aka.ms/conductor/install.ps1 | iex
#
# This script:
#   1. Checks for uv (installs it if missing)
#   2. Fetches the latest Conductor release from GitHub (or uses -Source override)
#   3. Downloads and verifies the constraints file (SHA-256)
#   4. Installs Conductor via uv tool install with pinned dependencies
#   5. Stops a registered `conductor service` task before the upgrade and
#      re-registers it with the new environment afterwards (restoring it if
#      anything fails); see "conductor service across the upgrade"
#
# Private / mirrored package index:
#   uv resolves Conductor's dependencies from https://pypi.org/simple by
#   default. On networks that block the public index, set UV_DEFAULT_INDEX
#   (uv's own setting -- this script does not need a Conductor-specific flag)
#   before running the installer:
#
#       $env:UV_DEFAULT_INDEX = "internal=https://<your-index-host>/simple/"
#
#   uv does NOT read pip's configuration, so `pip config set global.index-url`
#   alone has no effect here.
#
# Robustness features for upgrade-over-existing-install:
#   - Detects other running conductor processes; with -AutoStop kills them and
#     continues, otherwise prompts (or aborts if no TTY)
#   - Sweeps stale *.exe.old files left by previous failed updates
#   - Retries with backoff (2s, 5s, 10s) to absorb Defender / file-lock blips
#   - Rename-fallback: if uv can't remove the Scripts dir because of locks,
#     renames the whole conductor-cli tool dir out of the way and retries
#   - Verifies the install succeeded by running `conductor --version`
#
# Test hooks (used by tests/integration/test_install_scripts.py):
#   -Source <path-or-url>     OR   $env:CONDUCTOR_INSTALL_SOURCE
#       Install from this source (wheel path, directory, or git+ URL) instead
#       of the latest GitHub release. Skips constraints download.
#   -AutoStop                 OR   $env:CONDUCTOR_INSTALL_AUTO_STOP = '1'
#       If other conductor.exe processes are running, stop them and continue
#       without prompting. Without this flag, the script prompts when a TTY is
#       available, or aborts when running non-interactively.
#   -Force                    OR   $env:CONDUCTOR_INSTALL_FORCE = '1'
#       Skip the running-process check entirely. It does not skip the
#       `conductor service` checks: a registration for another Conductor home,
#       or one that cannot be read, still stops the upgrade.
#   -SkipPathUpdate           OR   $env:CONDUCTOR_INSTALL_SKIP_PATH_UPDATE = '1'
#       Skip the `uv tool update-shell` step so the install never edits the
#       user's PATH registry / profiles. The install-script tests install into
#       a throwaway UV_TOOL_BIN_DIR that must never leak into the real
#       environment (note: `uv tool update-shell` intentionally modifies the
#       shell and so ignores UV_NO_MODIFY_PATH).
#   -Extras <a,b>             OR   $env:CONDUCTOR_INSTALL_EXTRAS
#       Comma-separated optional extras to install (tui, aca,
#       claude-agent-sdk, pricing, service). These are *added to* the extras already recorded in
#       the existing install's uv receipt, which are preserved automatically --
#       `uv tool install --force` rewrites the tool's whole requirement set, so
#       an upgrade that named no extras used to silently uninstall
#       `[tui]`/`[aca]` (issue #441).
#   -NoPreserveExtras         OR   $env:CONDUCTOR_INSTALL_NO_PRESERVE_EXTRAS = '1'
#       Do not carry the existing install's extras forward. Use this to drop
#       back to a bare install.

[CmdletBinding()]
param(
    [string]$Source,
    [switch]$AutoStop,
    [switch]$Force,
    [switch]$SkipPathUpdate,
    [string]$Extras,
    [switch]$NoPreserveExtras
)

$ErrorActionPreference = 'Stop'

# Env-var fallbacks so the script works under `irm | iex` (no real params)
if (-not $Source   -and $env:CONDUCTOR_INSTALL_SOURCE)               { $Source   = $env:CONDUCTOR_INSTALL_SOURCE }
if (-not $AutoStop -and $env:CONDUCTOR_INSTALL_AUTO_STOP -eq '1')    { $AutoStop = $true }
if (-not $Force    -and $env:CONDUCTOR_INSTALL_FORCE     -eq '1')    { $Force    = $true }
if (-not $SkipPathUpdate -and $env:CONDUCTOR_INSTALL_SKIP_PATH_UPDATE -eq '1') { $SkipPathUpdate = $true }
if (-not $Extras  -and $env:CONDUCTOR_INSTALL_EXTRAS)                { $Extras   = $env:CONDUCTOR_INSTALL_EXTRAS }
if (-not $NoPreserveExtras -and $env:CONDUCTOR_INSTALL_NO_PRESERVE_EXTRAS -eq '1') { $NoPreserveExtras = $true }

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

function Write-Info { param([string]$Msg) Write-Host "  -> $Msg" -ForegroundColor Cyan }
function Write-Ok   { param([string]$Msg) Write-Host "  [OK] $Msg" -ForegroundColor Green }
function Write-Warn { param([string]$Msg) Write-Host "  [!] $Msg" -ForegroundColor Yellow }
function Write-Err  { param([string]$Msg) Write-Host "  [X] $Msg" -ForegroundColor Red; exit 1 }

function Get-UvToolsDir {
    # `uv tool dir` returns the canonical tools directory for the current uv install.
    # Fall back to known defaults if the command fails (older uv versions).
    try {
        $out = & uv tool dir 2>$null
        if ($global:LASTEXITCODE -eq 0 -and $out) {
            $line = ($out | Where-Object { $_ -and $_.Trim() } | Select-Object -First 1).Trim()
            if ($line -and (Test-Path -LiteralPath $line)) { return $line }
        }
    } catch { }
    foreach ($base in @($env:LOCALAPPDATA, $env:APPDATA)) {
        if ($base) {
            $candidate = Join-Path $base 'uv\tools'
            if (Test-Path -LiteralPath $candidate) { return $candidate }
        }
    }
    return $null
}

function Get-ConductorToolDir {
    # Probes both directory names Get-InstalledVersion knows about, so the
    # receipt lookup and the verification step agree about where the tool
    # lives.
    $tools = Get-UvToolsDir
    if (-not $tools) { return $null }
    foreach ($name in @('conductor-cli', 'conductor')) {
        $dir = Join-Path $tools $name
        if (Test-Path -LiteralPath (Join-Path $dir 'uv-receipt.toml')) { return $dir }
    }
    $dir = Join-Path $tools 'conductor-cli'
    if (Test-Path -LiteralPath $dir) { return $dir }
    return $null
}

function Get-ReceiptExtras {
    # Read the extras recorded in the existing install's uv tool receipt.
    #
    # `uv tool install --force` replaces the tool's entire requirement set, so
    # an upgrade that names no extras silently uninstalls [tui]/[aca] -- which
    # is exactly what `conductor update` used to do (issue #441). The receipt
    # is the only authoritative record of what the current install carries;
    # the CLI's `conductor.install_hint` reads the same file for its hints.
    #
    # Flattens newlines (uv may wrap the requirements array), splits the array
    # into one requirement object per chunk, and keeps this distribution's
    # entry -- so field order and extra `uv tool install --with` requirements
    # are both tolerated.
    $dir = Get-ConductorToolDir
    if (-not $dir) { return '' }
    $receipt = Join-Path $dir 'uv-receipt.toml'
    if (-not (Test-Path -LiteralPath $receipt)) { return '' }
    try {
        $text = (Get-Content -LiteralPath $receipt -Raw) -replace '\r?\n', ' '
    } catch {
        # A receipt that exists but cannot be read is NOT a bare install, so
        # do not report '' -- that would rebuild the tool without the extras
        # it records. Signal unreadability and let the caller warn; aborting
        # here would take away the reinstall that repairs this very state.
        return $null
    }
    $found = $false
    foreach ($chunk in ($text -split '\}')) {
        # Match the whole `name = "conductor-cli"` field rather than the bare
        # substring, so a `conductor-cli-plugin` requirement is not mistaken
        # for this one. `[-_.]` covers a non-canonical (PEP 503) spelling.
        if ($chunk -match 'name\s*=\s*"conductor[-_.]cli"') {
            $found = $true
            if ($chunk -match 'extras\s*=\s*\[([^\]]*)\]') {
                return ($Matches[1] -replace '["'' ]', '')
            }
        }
    }
    if (-not $found) { return $null }
    return ''
}

function Merge-Extras {
    # Merge comma-separated extras lists, dropping blanks/duplicates and
    # sorting so the generated spec is stable between runs (and comparable
    # as a string).
    #
    # Lower-cases before deduplicating so the result matches `install.sh`'s
    # `merge_extras`, whose `sort -u` is case-sensitive. Without it the two
    # installers disagree on mixed-case input.
    param([string]$A, [string]$B)
    $parts = @("$A", "$B") -join ','
    $names = $parts -split ',' |
        ForEach-Object { $_.Trim().ToLowerInvariant() } |
        Where-Object { $_ } |
        Sort-Object -Unique
    return ($names -join ',')
}

function Test-ExtrasKnown {
    # Refuse an extra this package does not declare. uv treats an unknown
    # extra as a *warning* and still exits 0, so without this a typo installs
    # nothing and reports success.
    param([string]$ExtrasList)
    if (-not $ExtrasList) { return }
    foreach ($name in ($ExtrasList -split ',')) {
        $trimmed = $name.Trim()
        if (-not $trimmed) { continue }
        if (@('tui', 'aca', 'claude-agent-sdk', 'pricing', 'service') -notcontains $trimmed) {
            Write-Err "unknown extra '$trimmed' (available: tui, aca, claude-agent-sdk, pricing, service)"
        }
    }
}

function Add-ExtrasToSource {
    # Wrap an install source in a PEP 508 direct reference carrying the
    # extras. uv accepts a git+ URL, a local directory, or a wheel path on
    # the right-hand side of the `@`.
    param([string]$InstallSource, [string]$ExtrasList)
    if (-not $ExtrasList) { return $InstallSource }
    return "conductor-cli[$ExtrasList] @ $InstallSource"
}

function Get-RunningConductorProcesses {
    # Returns a list of pscustomobjects: @{ Pid; Name; Path }
    # Excludes the current PowerShell process and its ancestors so we don't
    # flag ourselves when the user re-runs the script from inside a conductor
    # workflow shell.
    $excluded = @{}
    $excluded[[int]$PID] = $true
    try {
        $cur = Get-CimInstance Win32_Process -Filter "ProcessId = $PID"
        while ($cur -and $cur.ParentProcessId -gt 0 -and -not $excluded.ContainsKey([int]$cur.ParentProcessId)) {
            $excluded[[int]$cur.ParentProcessId] = $true
            $cur = Get-CimInstance Win32_Process -Filter "ProcessId = $($cur.ParentProcessId)"
        }
    } catch { }

    $results = @()
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name = 'conductor.exe'" -ErrorAction Stop
        foreach ($p in $procs) {
            if ($excluded.ContainsKey([int]$p.ProcessId)) { continue }
            $results += [pscustomobject]@{
                ProcessId = [int]$p.ProcessId
                Name      = $p.Name
                Path      = $p.ExecutablePath
            }
        }
    } catch { }
    return $results
}

function Stop-RunningConductorProcesses {
    # Stop running Conductor processes before upgrading (issue #711).
    # Tries `conductor stop --all --yes` first, which gives workflows that
    # support it a chance to shut down gracefully. Whatever is still running is
    # ended with Stop-Process; that is best-effort and can leave child
    # processes behind.
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Running
    )
    $exe = Get-FreshConductorExe
    if (-not $exe) {
        $cmd = Get-Command conductor -ErrorAction SilentlyContinue
        if ($cmd) { $exe = $cmd.Source }
    }

    $remaining = $Running
    if ($exe -and (Test-Path -LiteralPath $exe)) {
        Write-Info "Stopping running Conductor workflows via 'conductor stop --all --yes'..."
        $res = Invoke-NativeCapture -FilePath $exe -Arguments @('stop', '--all', '--yes') -CloseStdin
        # Retry without --yes only for a CLI that predates the option.
        if ($res.ExitCode -eq 2 -and $res.Output -match 'No such option.*yes') {
            $res = Invoke-NativeCapture -FilePath $exe -Arguments @('stop', '--all') -CloseStdin
        }
        if ($res.ExitCode -eq 0) {
            Write-Ok "Stopped running Conductor workflows"
        } else {
            Write-Warn "'$exe stop --all' exited with status $($res.ExitCode); falling back to Stop-Process."
            if ($res.Output) { Write-Warn $res.Output }
        }
        # @() so a single survivor still has a Count on Windows PowerShell 5.1.
        $remaining = @(Get-RunningConductorProcesses)
    } else {
        Write-Warn "No conductor executable found; stopping processes directly."
    }

    if ($remaining -and $remaining.Count -gt 0) {
        foreach ($r in $remaining) {
            try {
                Stop-Process -Id $r.ProcessId -Force -ErrorAction Stop
                Write-Ok "Stopped PID $($r.ProcessId)"
            } catch {
                Write-Warn "Could not stop PID $($r.ProcessId): $($_.Exception.Message)"
            }
        }
        Start-Sleep -Seconds 1
    }
}

function Remove-StaleOldFiles {
    param([string]$ScriptsDir)
    if (-not $ScriptsDir -or -not (Test-Path -LiteralPath $ScriptsDir)) { return }
    $stale = Get-ChildItem -LiteralPath $ScriptsDir -Filter '*.old' -ErrorAction SilentlyContinue
    foreach ($f in $stale) {
        try {
            Remove-Item -LiteralPath $f.FullName -Force -ErrorAction Stop
        } catch {
            Write-Warn "Could not remove stale file $($f.FullName): $($_.Exception.Message)"
        }
    }
}

function Format-ProcessArgument {
    # Quote an argument that contains whitespace so Start-Process passes it as
    # one argv element. See the note in Invoke-UvInstall.
    param([string]$Value)
    if ($Value -notmatch '\s') { return $Value }
    # Double any trailing backslashes so they escape each other rather than
    # the closing quote, and escape embedded quotes.
    $escaped = $Value -replace '(\\+)$', '$1$1' -replace '"', '\"'
    return '"' + $escaped + '"'
}

function Invoke-UvInstall {
    param(
        [string]$InstallSource,
        [string]$ConstraintsFile,
        [string]$LogDir
    )
    # Returns @{ ExitCode; Stdout; Stderr } for one attempt.
    $stdoutFile = Join-Path $LogDir ("uv-stdout-{0}.log" -f ([guid]::NewGuid().ToString('N').Substring(0,6)))
    $stderrFile = Join-Path $LogDir ("uv-stderr-{0}.log" -f ([guid]::NewGuid().ToString('N').Substring(0,6)))

    # Start-Process joins -ArgumentList with spaces and does NOT quote the
    # elements, so a PEP 508 direct reference ("conductor-cli[tui] @ <src>")
    # would reach uv as three separate arguments and the extras would be
    # silently dropped. Same hazard for a temp path containing a space.
    $argList = @('tool', 'install', '--force', (Format-ProcessArgument $InstallSource))
    if ($ConstraintsFile) { $argList += @('-c', (Format-ProcessArgument $ConstraintsFile)) }

    # Not -Wait: the child is tracked so an interrupted run can wait for it
    # before restoring the service, instead of racing a still-running uv.
    $proc = Start-Process -FilePath 'uv' `
        -ArgumentList $argList `
        -NoNewWindow -PassThru `
        -RedirectStandardOutput $stdoutFile `
        -RedirectStandardError  $stderrFile
    $script:InstallChild = $proc
    $null = $proc.Handle  # cache the handle so ExitCode survives exit
    while (-not $proc.WaitForExit(250)) { }
    $script:InstallChild = $null

    $stdout = if (Test-Path -LiteralPath $stdoutFile) { Get-Content -LiteralPath $stdoutFile -Raw } else { '' }
    $stderr = if (Test-Path -LiteralPath $stderrFile) { Get-Content -LiteralPath $stderrFile -Raw } else { '' }
    return @{
        ExitCode = $proc.ExitCode
        Stdout   = $stdout
        Stderr   = $stderr
    }
}

function Test-LockError {
    param([string]$Output)
    if (-not $Output) { return $false }
    $lower = $Output.ToLower()
    foreach ($needle in @('access is denied', 'failed to remove directory', 'used by another process', 'cannot access the file')) {
        if ($lower.Contains($needle)) { return $true }
    }
    return $false
}

function Test-GitHostFailure {
    # True when uv could not reach the *git remote* it fetches Conductor
    # itself from. Checked before the index classifier because uv reports a
    # failed git fetch with the same "failed to fetch" wording it uses for the
    # index, and the remedies are completely different: no index setting fixes
    # a blocked github.com.
    param([string]$Output)
    if (-not $Output) { return $false }
    return $Output.ToLowerInvariant().Contains('git operation failed')
}

function Test-DefinitiveIndexBlock {
    # Tier 1: uv states it gave up, or the condition is a policy, DNS, or TLS
    # fact that a 2-second backoff cannot change. Safe to stop retrying.
    param([string]$Output)
    if (-not $Output) { return $false }
    if (Test-GitHostFailure -Output $Output) { return $false }
    $lower = $Output.ToLowerInvariant()
    $needles = @(
        'failed to fetch',
        'request failed after',
        '401 unauthorized',
        '403 forbidden',
        '407 proxy authentication required',
        'dns error',
        'invalid peer certificate',
        'self-signed certificate',
        'certificate verify failed',
        'proxyerror',
        'tls connect error'
    )
    foreach ($needle in $needles) {
        if ($lower.Contains($needle)) { return $true }
    }
    return $false
}

function Test-NetworkBlockError {
    # True when uv's output looks like the package index was unreachable
    # rather than a transient local failure: a blocked/filtered network, an
    # intercepting proxy, or a TLS-inspecting middlebox. Deliberately generic
    # -- Conductor ships no default mirror and makes no assumption about
    # whose network this is.
    #
    # Every needle names a *failure*, never merely a host. Matching on
    # 'pypi.org' alone reported an integrity failure ("hash mismatch for
    # https://files.pythonhosted.org/...") as an unreachable index, which is
    # the worst available answer for a supply-chain signal.
    #
    # Tier 2 adds connection-level failures that a retry may genuinely fix (a
    # VPN blip, a reset mid-download). Those still produce index guidance if
    # they are what the run *finally* failed on, but they never cut the retry
    # schedule short -- only Test-DefinitiveIndexBlock does that.
    param([string]$Output)
    if (-not $Output) { return $false }
    if (Test-GitHostFailure -Output $Output) { return $false }
    if (Test-DefinitiveIndexBlock -Output $Output) { return $true }
    $lower = $Output.ToLowerInvariant()
    $needles = @(
        'error sending request',
        'connection refused',
        'connection reset',
        'operation timed out'
    )
    foreach ($needle in $needles) {
        if ($lower.Contains($needle)) { return $true }
    }
    return $false
}

function Get-RedactedUrl {
    # Strip userinfo from a URL. An index URL is a documented place to put
    # credentials, and the line that prints it reaches the terminal and every
    # CI log that captures the installer.
    param([string]$Url)
    return ($Url -replace '://[^/@]*@', '://***@')
}

function Write-IndexOverrideInfo {
    # Report the package index uv will resolve against, if the environment
    # overrides the default. uv reads UV_DEFAULT_INDEX (current) and
    # UV_INDEX_URL (deprecated but still honored); it does NOT read pip's
    # configuration. Printing it makes "did my override actually apply?"
    # answerable from the install log alone.
    if ($env:UV_DEFAULT_INDEX) {
        Write-Info "Package index (UV_DEFAULT_INDEX): $(Get-RedactedUrl $env:UV_DEFAULT_INDEX)"
    } elseif ($env:UV_INDEX_URL) {
        Write-Info "Package index (UV_INDEX_URL): $(Get-RedactedUrl $env:UV_INDEX_URL)"
    }
}

function Write-IndexGuidance {
    # Guidance for a failure that looks like a blocked/unreachable index.
    Write-Host ""
    Write-Host "  A package index this installer needs could not be reached." -ForegroundColor Yellow
    Write-Host ""
    Write-Host "  The most common cause is a network that blocks direct access to the"
    Write-Host "  public Python package index (pypi.org / files.pythonhosted.org)."
    Write-Host "  Managed or corporate devices often require all packages to come from"
    Write-Host "  an internal mirror."
    Write-Host ""
    if ($env:UV_DEFAULT_INDEX -or $env:UV_INDEX_URL) {
        Write-Host "  An index override is already set (shown above), so uv did not use the"
        Write-Host "  public index. Check that the URL is correct and reachable from this"
        Write-Host "  machine, and that any credentials it needs are supplied."
        Write-Host ""
    } else {
        Write-Host "  If your organization provides a PyPI mirror or proxy, point uv at it"
        Write-Host "  and re-run this installer:"
        Write-Host ""
        Write-Host '      $env:UV_DEFAULT_INDEX = "internal=https://<your-index-host>/simple/"' -ForegroundColor Cyan
        Write-Host '      irm https://aka.ms/conductor/install.ps1 | iex' -ForegroundColor Cyan
        Write-Host ""
        Write-Host "  To persist it for future shells (including 'conductor update --apply'),"
        Write-Host "  set it once and open a new terminal:"
        Write-Host ""
        Write-Host '      setx UV_DEFAULT_INDEX "internal=https://<your-index-host>/simple/"' -ForegroundColor Cyan
        Write-Host ""
        Write-Host "  If pip already works through your organization's mirror, reuse its"
        Write-Host "  configured URL without printing credentials into this installer log:"
        Write-Host ""
        Write-Host '      $pipIndex = pip config get global.index-url 2>$null' -ForegroundColor Cyan
        Write-Host '      if ($pipIndex) {' -ForegroundColor Cyan
        Write-Host '          $env:UV_DEFAULT_INDEX = "internal=$pipIndex"' -ForegroundColor Cyan
        Write-Host '          irm https://aka.ms/conductor/install.ps1 | iex' -ForegroundColor Cyan
        Write-Host '      } else {' -ForegroundColor Cyan
        Write-Host '          Write-Host "No pip global.index-url; use the approved mirror URL above."' -ForegroundColor Cyan
        Write-Host '      }' -ForegroundColor Cyan
        Write-Host ""
    }
    Write-Host "  Notes:"
    Write-Host "    * uv does not read pip's configuration. Setting"
    Write-Host '      "pip config set global.index-url ..." alone has no effect here.'
    Write-Host "    * Ask your IT or platform team for the index URL. Conductor ships no"
    Write-Host "      default mirror and never redirects your packages on its own."
    Write-Host "    * For credentials, name the index (the 'internal=' prefix above) and"
    Write-Host "      set UV_INDEX_INTERNAL_USERNAME / UV_INDEX_INTERNAL_PASSWORD, or"
    Write-Host "      embed them in the URL."
    Write-Host "    * If the error mentions a certificate, the network is inspecting TLS."
    Write-Host "      Trust your organization CA via SSL_CERT_FILE, or set UV_SYSTEM_CERTS=1."
    Write-Host "      On uv older than 0.11, use the legacy UV_NATIVE_TLS=1 setting."
    Write-Host "    * If the error mentions a proxy (407), set HTTPS_PROXY / NO_PROXY."
    Write-Host ""
    Write-Host "  Details: https://github.com/microsoft/conductor#installing-behind-a-proxy-or-private-package-index"
    Write-Host ""
}

function Write-GitHostGuidance {
    # Guidance for a failure fetching Conductor's own git repository. Kept
    # separate from the index guidance because no index setting can fix it.
    Write-Host ""
    Write-Host "  Conductor's source repository could not be reached." -ForegroundColor Yellow
    Write-Host ""
    Write-Host "  This installer fetches Conductor itself from github.com. The error"
    Write-Host "  above is a git failure, not a package-index failure, so setting"
    Write-Host "  UV_DEFAULT_INDEX will not help."
    Write-Host ""
    Write-Host "  Check that this machine can reach github.com -- including any proxy"
    Write-Host "  (HTTPS_PROXY / NO_PROXY) or TLS inspection your network requires."
    Write-Host ""
    Write-Host "  Details: https://github.com/microsoft/conductor#installing-behind-a-proxy-or-private-package-index"
    Write-Host ""
}

function Get-HostArchitectureEvidence {
    # Raw facts about this machine's architecture. Every probe is optional: one
    # that is unavailable (Windows PowerShell 5.1 on an older .NET, a locked-down
    # registry) leaves its field empty instead of failing the install.
    $evidence = @{
        IsWindows             = $false
        ProcessorArchitecture = $env:PROCESSOR_ARCHITECTURE
        ProcessorArchiteW6432 = $env:PROCESSOR_ARCHITEW6432
        NativeArchitecture    = $null
        OSArchitecture        = $null
    }
    try { $evidence.IsWindows = ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT) } catch { }
    if ($evidence.IsWindows) {
        try {
            # The machine-wide value names the native architecture even when this
            # shell runs under x64 or x86 emulation.
            $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment'
            $evidence.NativeArchitecture = (Get-ItemProperty -LiteralPath $key -Name PROCESSOR_ARCHITECTURE -ErrorAction Stop).PROCESSOR_ARCHITECTURE
        } catch { }
    }
    try { $evidence.OSArchitecture = "$([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture)" } catch { }
    return $evidence
}

function Get-WindowsHostArchitecture {
    # 'ARM64', 'AMD64' or 'X86' for a Windows host, otherwise $null (not
    # Windows, or nothing could tell). Any native ARM64 evidence wins over this
    # process's own bitness: an emulated x64 or x86 PowerShell on ARM64 reports
    # AMD64/x86 in PROCESSOR_ARCHITECTURE but ARM64 in PROCESSOR_ARCHITEW6432.
    # This describes the machine, not the Python uv selects.
    param($Evidence)
    try {
        if (-not $Evidence) { $Evidence = Get-HostArchitectureEvidence }
        if (-not $Evidence -or -not $Evidence.IsWindows) { return $null }
        $names = @()
        foreach ($raw in @($Evidence.ProcessorArchiteW6432, $Evidence.NativeArchitecture,
                $Evidence.OSArchitecture, $Evidence.ProcessorArchitecture)) {
            if (-not $raw) { continue }
            switch ("$raw".Trim().ToUpperInvariant()) {
                'ARM64' { $names += 'ARM64' }
                'AMD64' { $names += 'AMD64' }
                'X64'   { $names += 'AMD64' }
                'X86'   { $names += 'X86' }
            }
        }
        if ($names -contains 'ARM64') { return 'ARM64' }
        if ($names.Count -gt 0) { return $names[0] }
    } catch { }
    return $null
}

function Test-WindowsArm64Host {
    param($Evidence)
    return ((Get-WindowsHostArchitecture -Evidence $Evidence) -eq 'ARM64')
}

function Get-NativeBuildFailure {
    # Classify uv output as a failed source build of a dependency that has
    # shipped without Windows ARM64 wheels: tiktoken (pulled in by older
    # releases) or cryptography. Returns $null, or @{ Packages; MissingRust }.
    #
    # Naming the package is not enough -- uv also names packages in resolver
    # hints and "was included because" lines -- so the output must show that
    # its build failed, or that it was being built when Rust was missing.
    # MissingRust is the only conclusive case: a retry cannot install a
    # compiler. Anything else may be transient and keeps the retry schedule.
    param([string]$Output)
    if (-not $Output) { return $null }
    $pkg = '[`''"]?(tiktoken|cryptography)(?![\w-])'
    $failurePrefix = '(?i)(?:failed to (?:build|download and build|prepare metadata for)|failed building wheel for|error building wheel for)\s+'
    $failedRe = $failurePrefix + $pkg
    $buildingRe = '(?i)(?:building wheel for|building)\s+' + $pkg
    $lower = $Output.ToLowerInvariant()
    $missingRust = $false
    $needles = @(
        "can't find rust compiler",
        'cargo, the rust package manager, is not installed',
        'requires rust and cargo',
        "'cargo' is not recognized",
        "'rustc' is not recognized"
    )
    foreach ($needle in $needles) {
        if ($lower.Contains($needle)) { $missingRust = $true; break }
    }
    $packages = @()
    foreach ($m in [regex]::Matches($Output, $failedRe)) { $packages += $m.Groups[1].Value.ToLowerInvariant() }
    if ($packages.Count -eq 0 -and $missingRust -and -not [regex]::IsMatch($Output, $failurePrefix + '[`''"]?[\w-]+')) {
        foreach ($m in [regex]::Matches($Output, $buildingRe)) { $packages += $m.Groups[1].Value.ToLowerInvariant() }
    }
    if ($packages.Count -eq 0) { return $null }
    return @{ Packages = [string[]]@($packages | Sort-Object -Unique); MissingRust = $missingRust }
}

function Test-OutputTargetsArm64 {
    # True when uv's output itself shows a Windows ARM64 build target. Without
    # this, the ARM64 host alone does not say which Python uv selected.
    param([string]$Output)
    if (-not $Output) { return $false }
    $lower = $Output.ToLowerInvariant()
    foreach ($needle in @('win_arm64', 'windows-aarch64', 'aarch64-pc-windows')) {
        if ($lower.Contains($needle)) { return $true }
    }
    return $false
}

function Write-PythonSelectionInfo {
    # Report uv's own Python selection, so "did UV_PYTHON apply?" is answerable
    # from the install log. Never changed by this script.
    if ($env:UV_PYTHON) {
        Write-Info "Python selection (UV_PYTHON): $env:UV_PYTHON"
    }
}

function Write-Arm64BuildGuidance {
    # Guidance for a Windows ARM64 host whose install failed compiling a
    # dependency from source. Points at uv's UV_PYTHON; never sets it.
    param([string[]]$Packages, [switch]$TargetsArm64)
    $names = (@($Packages) | ForEach-Object { "'$_'" }) -join ' and '
    Write-Host ""
    Write-Host "  A dependency ($names) had to be compiled from source, and the build failed." -ForegroundColor Yellow
    Write-Host ""
    Write-Host "  This machine runs Windows on ARM64. Some of Conductor's dependencies"
    Write-Host "  publish no Windows ARM64 wheels, so with an ARM64 Python uv has to build"
    Write-Host "  them from source, which needs a Rust toolchain and native build tools."
    if ($TargetsArm64) {
        Write-Host "  The output above shows uv building for Windows ARM64."
    } else {
        Write-Host "  The output above does not show which Python uv selected; if it was an"
        Write-Host "  ARM64 Python, that is the likely cause."
    }
    Write-Host ""
    Write-Host "  Windows 11 runs x64 programs under emulation, and these packages publish"
    Write-Host "  x64 wheels. Ask uv to install Conductor with an x64 Python and re-run:"
    Write-Host ""
    Write-Host "      `$env:UV_PYTHON = 'cpython-3.12-windows-x86_64-none'" -ForegroundColor Cyan
    Write-Host '      irm https://aka.ms/conductor/install.ps1 | iex' -ForegroundColor Cyan
    Write-Host ""
    if ($env:UV_PYTHON) {
        Write-Host "  UV_PYTHON is already set to '$($env:UV_PYTHON)', and uv used that"
        Write-Host "  selection. Check that it names an x64 Python."
        Write-Host ""
    }
    Write-Host "  Notes:"
    Write-Host "    * UV_PYTHON selects the Python uv installs Conductor with, not the"
    Write-Host "      'python' on PATH. uv downloads that x64 build if it is missing."
    Write-Host "    * To use an x64 Python you already have, set UV_PYTHON to its quoted"
    Write-Host "      absolute path instead."
    Write-Host "    * It applies to this shell only. Set it again for later upgrades;"
    Write-Host "      'conductor update --apply' passes it on to this installer."
    Write-Host "    * Installing Rust alone is not a complete fix."
    Write-Host ""
    Write-Host "  Details: https://github.com/microsoft/conductor#windows-arm64"
    Write-Host ""
}

function Move-ConductorToolDirAside {
    # Rename the entire conductor-cli tool dir to conductor-cli.old-<ts>.
    # Returns the path of the renamed directory, or $null if it didn't exist
    # or rename failed.
    $current = Get-ConductorToolDir
    if (-not $current) { return $null }
    $stamp = (Get-Date).ToString('yyyyMMddHHmmssfff')
    $renamed = "$current.old-$stamp"
    try {
        # On Windows, Move-Item across same volume is a rename -- atomic and
        # works even if files inside are locked, as long as no handles point
        # at the *directory* itself.
        Move-Item -LiteralPath $current -Destination $renamed -Force -ErrorAction Stop
        return $renamed
    } catch {
        Write-Warn "Could not rename $current aside: $($_.Exception.Message)"
        return $null
    }
}

function Get-FreshConductorExe {
    # The freshly installed conductor.exe inside uv's tool directory, or
    # $null. Resolved from the tool dir rather than PATH so a stale shim
    # earlier on PATH is never mistaken for the install that just happened.
    $tools = Get-UvToolsDir
    if (-not $tools) { return $null }
    foreach ($name in @('conductor-cli', 'conductor')) {
        $exe = Join-Path (Join-Path (Join-Path $tools $name) 'Scripts') 'conductor.exe'
        if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
    }
    return $null
}

function Get-NewShellConductorVersion {
    # Run the freshly installed `conductor --version` without relying on our
    # parent's PATH cache. Returns the printed version string or $null.
    try {
        $exe = Get-FreshConductorExe
        if (-not $exe) {
            $cmd = Get-Command conductor -ErrorAction SilentlyContinue
            if ($cmd) { $exe = $cmd.Source }
        }
        if (-not $exe -or -not (Test-Path -LiteralPath $exe)) { return $null }

        $r = Invoke-NativeCapture -FilePath $exe -Arguments @('--version')
        if ($r.ExitCode -eq 0 -and $r.Output -match '(\d+\.\d+\.\d+[^\s]*)') { return $Matches[1] }
    } catch { }
    return $null
}

function Invoke-NativeCapture {
    # PS5.1 treats redirected native stderr as errors, even on successful exit.
    param([string]$FilePath, [string[]]$Arguments, [switch]$CloseStdin)
    $ErrorActionPreference = 'Continue'
    $global:LASTEXITCODE = $null
    try {
        if ($CloseStdin) {
            # An empty pipeline gives the child a closed stdin, so it cannot prompt.
            $out = $null | & $FilePath @Arguments 2>&1 | ForEach-Object { "$_" } | Out-String
        } else {
            $out = & $FilePath @Arguments 2>&1 | ForEach-Object { "$_" } | Out-String
        }
    } catch {
        return @{ ExitCode = -1; Output = "$($_.Exception.Message)" }
    }
    if ($null -eq $global:LASTEXITCODE) {
        return @{ ExitCode = -1; Output = ("$out`nNo native exit status was reported.").Trim() }
    }
    return @{ ExitCode = $global:LASTEXITCODE; Output = "$out".Trim() }
}

# ---------------------------------------------------------------------------
# `conductor service` across the upgrade (issue #694)
# ---------------------------------------------------------------------------
#
# A registered supervisor is a logon task running `<tool-venv>\Scripts\
# pythonw.exe -P -m conductor.service.daemon`. Replacing that venv underneath
# it leaves Task Scheduler restarting a half-written environment, so the
# installer owns the whole lifecycle: inspect the task before changing
# anything, persistently disable and end it, upgrade, re-register it through
# the new executable, and restore it natively if anything fails on the way.
#
# Nothing here runs the Conductor being replaced: a broken install must stay
# repairable. The task XML is read with `schtasks /Query /XML` and parsed
# here, never executed. The task name, home parsing and command-line rules
# mirror src/conductor/service/platforms/windows.py, which is the contract.
#
# Persistent enablement is the restart-intent signal: `conductor service stop`
# disables the task, so only a task that was enabled before the upgrade is
# run again afterwards. Windows registrations capture no PATH.

function Get-ServiceTaskName { return 'Conductor Service' }

function Get-ServiceStopTimeoutSeconds { return 30 }

function Reset-ServiceState {
    $script:Svc = @{
        Found       = $false   # a registration for this Conductor home exists
        Enabled     = $false   # persistent enablement before the upgrade
        Interpreter = $null
        Home        = $null
        Xml         = $null
        Work        = $null    # recovery snapshot, outside the environment being replaced
        Stopped     = $false   # this run disabled supervision; recovery is armed
        Done        = $false   # re-registration succeeded; nothing to recover
        RecoveryRan = $false
        RefreshAttempted = $false
    }
}

function Invoke-Schtasks {
    # schtasks.exe with an explicit exit code; callers check it.
    param([string[]]$Arguments)
    return Invoke-NativeCapture -FilePath 'schtasks' -Arguments $Arguments
}

function Get-ServiceTaskXml {
    # The registered task's XML from `schtasks /Query /XML` (the manager's own
    # contract), or $null when no such task exists. Throws when it cannot
    # tell: an unreadable registration is never mistaken for absence.
    $previous = $null
    try { $previous = [Console]::OutputEncoding; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
    try {
        $r = Invoke-Schtasks @('/Query', '/TN', (Get-ServiceTaskName), '/XML', 'ONE')
    } finally {
        if ($previous) { try { [Console]::OutputEncoding = $previous } catch { } }
    }
    if ($r.ExitCode -eq 0) { return $r.Output }
    $detail = "$($r.Output)".ToLowerInvariant()
    if ($r.ExitCode -eq 1 -and ($detail.Contains('the system cannot find the file specified') -or
            $detail.Contains('0x80070002'))) {
        return $null
    }
    # schtasks words "not found" in the user's language; ask the API instead.
    if (Test-ServiceTaskMissing) { return $null }
    throw "schtasks /Query exited with $($r.ExitCode): $($r.Output)"
}

function Test-ServiceTaskMissing {
    # Locale-independent absence check through the Task Scheduler API:
    # GetTask fails with 0x80070002 only when the task does not exist.
    try {
        $scheduler = New-Object -ComObject 'Schedule.Service'
        $scheduler.Connect()
        [void]$scheduler.GetFolder('\').GetTask((Get-ServiceTaskName))
        return $false
    } catch {
        $ex = $_.Exception
        while ($ex) {
            if ($ex.HResult -eq -2147024894) { return $true }
            $ex = $ex.InnerException
        }
        return $false
    }
}

function Get-ServiceTaskInstanceCount {
    # Running instances of the task, from the Task Scheduler API.
    param([switch]$IncludeUnregistered)
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    if ($IncludeUnregistered) {
        # Deleting a task does not stop its program; include hidden running instances.
        $path = '\' + (Get-ServiceTaskName)
        $count = 0
        foreach ($instance in $scheduler.GetRunningTasks(1)) {
            if ([string]::Equals($instance.Path, $path, [System.StringComparison]::OrdinalIgnoreCase)) {
                $count++
            }
        }
        return $count
    }
    return [int]$scheduler.GetFolder('\').GetTask((Get-ServiceTaskName)).GetInstances(0).Count
}

function Split-WindowsCommandLine {
    # CommandLineToArgvW rules, matching split_windows_cmdline in
    # conductor.service.platforms.windows (the inverse of list2cmdline).
    param([string]$Arguments)
    $result = New-Object System.Collections.Generic.List[string]
    $current = New-Object System.Text.StringBuilder
    $inQuotes = $false
    $hasArg = $false
    $n = $Arguments.Length
    $i = 0
    while ($i -lt $n) {
        $ch = $Arguments[$i]
        if ($ch -eq [char]92) {
            $j = $i
            while ($j -lt $n -and $Arguments[$j] -eq [char]92) { $j++ }
            $count = $j - $i
            if ($j -lt $n -and $Arguments[$j] -eq [char]34) {
                [void]$current.Append([string][char]92 * (($count - ($count % 2)) / 2))
                if ($count % 2) {
                    [void]$current.Append([char]34)
                    $j++
                }
            } else {
                [void]$current.Append([string][char]92 * $count)
            }
            $i = $j
            $hasArg = $true
            continue
        }
        if ($ch -eq [char]34) {
            $inQuotes = -not $inQuotes
            $hasArg = $true
        } elseif (($ch -eq [char]32 -or $ch -eq [char]9) -and -not $inQuotes) {
            if ($hasArg) {
                $result.Add($current.ToString())
                [void]$current.Clear()
                $hasArg = $false
            }
        } else {
            [void]$current.Append($ch)
            $hasArg = $true
        }
        $i++
    }
    if ($hasArg) { $result.Add($current.ToString()) }
    return ,$result.ToArray()
}

function Get-HomeFromArgs {
    # `--home <dir>` / `--home=<dir>` from a daemon command line, or $null.
    param([string[]]$Items)
    for ($k = 0; $k -lt $Items.Count; $k++) {
        $item = $Items[$k]
        if ($item -ceq '--home' -and ($k + 1) -lt $Items.Count) {
            $value = $Items[$k + 1]
            if ($value.Trim()) { return $value }
            return $null
        }
        if ($item.StartsWith('--home=', [System.StringComparison]::Ordinal)) {
            $value = $item.Substring(7)
            if ($value.Trim()) { return $value }
            return $null
        }
    }
    return $null
}

function Read-ServiceTaskDefinition {
    # @{ Enabled; Interpreter; Home } from a task Conductor registered.
    # Throws for anything else: an ambiguous definition is never guessed at.
    param([string]$Xml)
    $text = $Xml.TrimStart([char]0xFEFF)
    $marker = $text.IndexOf('?>')
    if ($marker -ge 0) { $text = $text.Substring($marker + 2) }
    $doc = New-Object System.Xml.XmlDocument
    try {
        $doc.LoadXml($text)
    } catch {
        throw "the task XML could not be parsed: $($_.Exception.Message)"
    }
    $ns = New-Object System.Xml.XmlNamespaceManager($doc.NameTable)
    $ns.AddNamespace('t', 'http://schemas.microsoft.com/windows/2004/02/mit/task')
    $enabledNode = $doc.SelectSingleNode('/t:Task/t:Settings/t:Enabled', $ns)
    $commandNode = $doc.SelectSingleNode('/t:Task/t:Actions/t:Exec/t:Command', $ns)
    $argsNode = $doc.SelectSingleNode('/t:Task/t:Actions/t:Exec/t:Arguments', $ns)
    if (-not $enabledNode) { throw 'the task does not record whether it is enabled' }
    switch ($enabledNode.InnerText.Trim().ToLowerInvariant()) {
        'true'  { $enabled = $true }
        'false' { $enabled = $false }
        default { throw "unknown task enablement '$($enabledNode.InnerText)'" }
    }
    if (-not $commandNode -or -not $argsNode) { throw 'the task has no daemon command line' }
    $interpreter = $commandNode.InnerText
    [string[]]$argv = Split-WindowsCommandLine $argsNode.InnerText
    if ($argv.Count -lt 3 -or $argv[0] -cne '-P' -or $argv[1] -cne '-m' -or
        $argv[2] -cne 'conductor.service.daemon') {
        throw 'the task does not run the Conductor service daemon'
    }
    if (-not $interpreter -or -not [System.IO.Path]::IsPathRooted($interpreter)) {
        throw 'the task does not name an absolute interpreter'
    }
    $home_ = Get-HomeFromArgs $argv
    if (-not $home_) { throw 'the Conductor home the task supervises could not be determined' }
    return @{ Enabled = $enabled; Interpreter = $interpreter; Home = $home_ }
}

function Get-TargetConductorHome {
    # The Conductor home this installer upgrades: $env:CONDUCTOR_HOME or
    # ~\.conductor, expanded and absolute (conductor.service.config).
    $userHome = $env:USERPROFILE
    if (-not $userHome) { $userHome = [Environment]::GetFolderPath('UserProfile') }
    $raw = $env:CONDUCTOR_HOME
    if ($raw) {
        if ($raw -eq '~' -or $raw.StartsWith('~\') -or $raw.StartsWith('~/')) {
            $raw = $userHome + $raw.Substring(1)
        }
    } else {
        $raw = Join-Path $userHome '.conductor'
    }
    if (-not [System.IO.Path]::IsPathRooted($raw)) {
        # Relative to where Conductor itself would run: this shell's location.
        $raw = Join-Path (Get-Location -PSProvider FileSystem).ProviderPath $raw
    }
    return [System.IO.Path]::GetFullPath($raw)
}

function Get-NormalizedServicePath {
    param([string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    $root = [System.IO.Path]::GetPathRoot($full)
    if ($full.Length -gt $root.Length) { $full = $full.TrimEnd('\', '/') }
    return $full
}

function Test-SameServicePath {
    # Paths compared the way the filesystem would (case-insensitively).
    param([string]$A, [string]$B)
    if (-not $A -or -not $B) { return $false }
    try {
        return [string]::Equals((Get-NormalizedServicePath $A), (Get-NormalizedServicePath $B),
            [System.StringComparison]::OrdinalIgnoreCase)
    } catch {
        return $false
    }
}

function Stop-ServiceIndeterminate {
    param([string]$Reason)
    Write-Host ""
    Write-Warn "Could not safely determine the Conductor service registration: $Reason"
    Write-Host "  Nothing has been stopped or changed. Inspect the '$(Get-ServiceTaskName)' scheduled"
    Write-Host "  task, fix or remove it, then re-run the installer. -Force does not bypass this"
    Write-Host "  check: upgrading underneath a running supervisor leaves it restarting a"
    Write-Host "  half-replaced environment."
    Write-Host ""
    Write-Err "Aborted: the Conductor service registration is indeterminate."
}

function Stop-ServiceForeign {
    param([string]$RegisteredHome, [string]$TargetHome)
    Write-Host ""
    Write-Warn "The Conductor service registered for this user supervises $RegisteredHome,"
    Write-Warn "not the Conductor home this installer is upgrading ($TargetHome)."
    Write-Host "  Its supervisor would keep running while its environment is rewritten, so"
    Write-Host "  nothing has been stopped or changed. Re-run the installer with that home:"
    Write-Host ""
    Write-Host ("      `$env:CONDUCTOR_HOME = '{0}'" -f ($RegisteredHome -replace "'", "''")) -ForegroundColor Cyan
    Write-Host '      irm https://aka.ms/conductor/install.ps1 | iex' -ForegroundColor Cyan
    Write-Host ""
    Write-Err "Aborted: the Conductor service belongs to another Conductor home (-Force does not bypass this)."
}

function Invoke-ServicePreflight {
    # Discover the registration and decide whether this upgrade may proceed.
    # Runs before anything is changed, and regardless of -Force.
    try {
        $xml = Get-ServiceTaskXml
    } catch {
        Stop-ServiceIndeterminate "Task Scheduler could not report the '$(Get-ServiceTaskName)' task: $($_.Exception.Message)"
    }
    if (-not $xml) {
        Write-Info "No Conductor service registration found (Task Scheduler); nothing to stop."
        return
    }
    try {
        $definition = Read-ServiceTaskDefinition $xml
    } catch {
        Stop-ServiceIndeterminate "$($_.Exception.Message)"
    }
    $target = Get-TargetConductorHome
    if (-not (Test-SameServicePath $definition.Home $target)) {
        Stop-ServiceForeign $definition.Home $target
    }
    $script:Svc.Found = $true
    $script:Svc.Enabled = $definition.Enabled
    $script:Svc.Interpreter = $definition.Interpreter
    $script:Svc.Home = $definition.Home
    $script:Svc.Xml = $xml
    if ($definition.Enabled) {
        Write-Info "Found the Conductor service (Task Scheduler, enabled) for $($definition.Home)"
    } else {
        Write-Info "Found the Conductor service (Task Scheduler, stopped and disabled) for $($definition.Home)"
    }
}

function Stop-ServiceTask {
    # Persistently disable the task, end it, and confirm no instance is
    # running. Returns $null on success, otherwise what went wrong.
    $name = Get-ServiceTaskName
    $change = Invoke-Schtasks @('/Change', '/TN', $name, '/DISABLE')
    if ($change.ExitCode -ne 0) {
        return "schtasks /Change /DISABLE exited with $($change.ExitCode): $($change.Output)"
    }
    $end = Invoke-Schtasks @('/End', '/TN', $name)
    $deadline = (Get-Date).AddSeconds((Get-ServiceStopTimeoutSeconds))
    while ($true) {
        try {
            $count = Get-ServiceTaskInstanceCount
        } catch {
            $problem = "could not establish running instances: $($_.Exception.Message)"
            if ($end.ExitCode -ne 0) {
                $problem = "schtasks /End exited with $($end.ExitCode): $($end.Output); $problem"
            }
            return $problem
        }
        if ($count -eq 0) {
            try {
                $xml = Get-ServiceTaskXml
                if (-not $xml) { return 'the disabled task is no longer registered' }
                $definition = Read-ServiceTaskDefinition $xml
                if ($definition.Enabled) { return 'the task is still enabled after /DISABLE' }
            } catch {
                return "could not confirm persistent disablement: $($_.Exception.Message)"
            }
            return $null
        }
        if ($end.ExitCode -ne 0) {
            return "schtasks /End exited with $($end.ExitCode): $($end.Output) (the supervisor may still be running)"
        }
        if ((Get-Date) -ge $deadline) {
            return "it did not stop within $(Get-ServiceStopTimeoutSeconds)s (the supervisor may still be running)"
        }
        Start-Sleep -Milliseconds 200
    }
}

function Stop-ServiceForUpgrade {
    # Snapshot the registration, arm recovery, then stop supervision.
    if (-not $script:Svc.Found) { return }
    $work = Join-Path ([System.IO.Path]::GetTempPath()) ("conductor-service-recovery-{0}" -f ([guid]::NewGuid().ToString('N').Substring(0, 8)))
    try {
        New-Item -ItemType Directory -Path $work -Force | Out-Null
        [System.IO.File]::WriteAllText((Join-Path $work 'task.xml'), $script:Svc.Xml, [System.Text.Encoding]::Unicode)
        $lines = @(
            "manager=Task Scheduler",
            "task=$(Get-ServiceTaskName)",
            "enabled=$($script:Svc.Enabled)",
            "interpreter=$($script:Svc.Interpreter)",
            "home=$($script:Svc.Home)"
        )
        [System.IO.File]::WriteAllLines((Join-Path $work 'registration.txt'), [string[]]$lines)
    } catch {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
        Write-Err "Could not snapshot the Conductor service registration; nothing has been stopped. $($_.Exception.Message)"
    }
    $script:Svc.Work = $work
    # Armed before the first change, so a failure from here on restores it.
    $script:Svc.Stopped = $true
    Write-Info "Stopping the Conductor service for the upgrade..."
    $problem = Stop-ServiceTask
    if ($problem) {
        Write-Err "Could not stop the Conductor service: $problem. Not upgrading underneath it."
    }
    Write-Ok "Stopped and disabled the Conductor service (monitor runs were left running)"
}

function Get-ServiceInterpreterFor {
    # The interpreter `conductor service install` registers for an
    # environment: its windowless pythonw.exe when present.
    param([string]$EnvDir)
    $scripts = Join-Path $EnvDir 'Scripts'
    $windowless = Join-Path $scripts 'pythonw.exe'
    if (Test-Path -LiteralPath $windowless -PathType Leaf) { return $windowless }
    return (Join-Path $scripts 'python.exe')
}

function Test-ServiceEnvironment {
    # Probe startup imports without running reconciliation or launching monitors.
    param([string]$Interpreter)
    if (-not $Interpreter -or -not (Test-Path -LiteralPath $Interpreter -PathType Leaf)) { return $false }
    $probe = $Interpreter
    if ([System.IO.Path]::GetFileName($Interpreter) -ieq 'pythonw.exe') {
        $console = Join-Path (Split-Path -Parent $Interpreter) 'python.exe'
        if (-not (Test-Path -LiteralPath $console -PathType Leaf)) { return $false }
        $probe = $console
    }
    $code = "from pathlib import Path; import conductor.service.daemon, conductor.service.adapter, conductor.service.lock; from conductor.service.config import parse_config; parse_config('monitors: {}', Path('service.yaml'))"
    $r = Invoke-NativeCapture -FilePath $probe -Arguments @('-P', '-c', $code)
    return ($r.ExitCode -eq 0)
}

function Invoke-ServiceRefresh {
    # `conductor service install [--no-start]` from the new executable,
    # against the registration's Conductor home. Returns the exit code.
    param([string]$Exe, [string]$ConductorHome, [switch]$NoStart)
    $arguments = @('service', 'install')
    if ($NoStart) { $arguments += '--no-start' }
    $previous = $env:CONDUCTOR_HOME
    $env:CONDUCTOR_HOME = $ConductorHome
    try {
        $script:Svc.RefreshAttempted = $true
        $r = Invoke-NativeCapture -FilePath $Exe -Arguments $arguments
        if ($r.Output) { $r.Output -split "`r?`n" | ForEach-Object { Write-Host "    $_" } }
        return $r.ExitCode
    } finally {
        $env:CONDUCTOR_HOME = $previous
    }
}

function Get-ServiceRefreshProblem {
    # Confirm through Task Scheduler that the registration now runs
    # $Interpreter with enablement $Enabled. Returns $null or the problem.
    param([string]$Interpreter, [bool]$Enabled)
    try {
        $xml = Get-ServiceTaskXml
        if (-not $xml) { return 'the task is no longer registered' }
        $definition = Read-ServiceTaskDefinition $xml
    } catch {
        return "$($_.Exception.Message)"
    }
    if (-not (Test-SameServicePath $definition.Home $script:Svc.Home)) {
        return "the task supervises $($definition.Home), not $($script:Svc.Home)"
    }
    if (-not (Test-SameServicePath $definition.Interpreter $Interpreter)) {
        return "the task runs $($definition.Interpreter), not $Interpreter"
    }
    if ($definition.Enabled -ne $Enabled) {
        return "the task's enablement is $($definition.Enabled), expected $Enabled"
    }
    return $null
}

function Invoke-ServiceFinalize {
    # Re-register the service through the verified new executable.
    if (-not $script:Svc.Stopped) { return }
    $exe = Get-FreshConductorExe
    if (-not $exe) {
        Write-Err "Could not find the newly installed conductor.exe in uv's tool directory; the Conductor service cannot be re-registered."
    }
    $version = Invoke-NativeCapture -FilePath $exe -Arguments @('--version')
    if ($version.ExitCode -ne 0) {
        Write-Err "The newly installed $exe does not run ('conductor --version' exited with $($version.ExitCode)); the Conductor service cannot be re-registered."
    }
    $newInterpreter = Get-ServiceInterpreterFor (Split-Path -Parent (Split-Path -Parent $exe))
    $help = Invoke-NativeCapture -FilePath $exe -Arguments @('service', 'install', '--help')
    if ($help.ExitCode -ne 0) {
        Write-Err "The installed Conductor has no 'conductor service install' command, so the Conductor service cannot be re-registered with it. Install a release with service support."
    }
    $plainHelp = $help.Output -replace '\x1b\[[0-?]*[ -/]*[@-~]', ''
    $hasNoStart = $plainHelp.Contains('--no-start')
    if ($script:Svc.Enabled) {
        Write-Info "Re-registering and restarting the Conductor service with $newInterpreter..."
        $code = Invoke-ServiceRefresh -Exe $exe -ConductorHome $script:Svc.Home
        if ($code -ne 0) {
            Write-Err "'conductor service install' exited with $code; the Conductor service could not be re-registered."
        }
        $problem = Get-ServiceRefreshProblem -Interpreter $newInterpreter -Enabled $true
        if ($problem) { Write-Err "Could not confirm the re-registered Conductor service: $problem." }
        Write-Ok "Restarted the Conductor service with the upgraded environment"
    } elseif ($hasNoStart) {
        Write-Info "Refreshing the stopped Conductor service registration with $newInterpreter (it stays disabled)..."
        $code = Invoke-ServiceRefresh -Exe $exe -ConductorHome $script:Svc.Home -NoStart
        if ($code -ne 0) {
            Write-Err "'conductor service install --no-start' exited with $code; the Conductor service registration could not be refreshed."
        }
        $problem = Get-ServiceRefreshProblem -Interpreter $newInterpreter -Enabled $false
        if ($problem) { Write-Err "Could not confirm the refreshed Conductor service registration: $problem." }
        Write-Ok "Refreshed the Conductor service registration; it remains stopped and disabled"
    } elseif (Test-SameServicePath $script:Svc.Interpreter $newInterpreter) {
        Write-Ok "The stopped Conductor service already runs $newInterpreter; no interpreter refresh is needed and it remains disabled and unchanged"
    } else {
        Write-Err "The installed Conductor lacks 'conductor service install --no-start', and the stopped service still points at $($script:Svc.Interpreter), not $newInterpreter. It was left disabled rather than started. Upgrade to a release with --no-start and re-run the installer, or run 'conductor service install' to re-register and start it."
    }
    $script:Svc.Done = $true
    Remove-Item -LiteralPath $script:Svc.Work -Recurse -Force -ErrorAction SilentlyContinue
    $script:Svc.Work = $null
}

function Restore-ServiceTaskDefinition {
    # Re-register the saved task XML, disabled; enabling is a separate,
    # guarded step. Returns $null on success, otherwise what went wrong.
    $snapshot = Join-Path $script:Svc.Work 'task.xml'
    if (-not (Test-Path -LiteralPath $snapshot -PathType Leaf)) { return 'the saved task definition is missing' }
    try {
        $text = [System.IO.File]::ReadAllText($snapshot)
        $marker = $text.IndexOf('?>')
        $body = if ($marker -ge 0) { $text.Substring($marker + 2) } else { $text }
        $doc = New-Object System.Xml.XmlDocument
        $doc.LoadXml($body.TrimStart([char]0xFEFF))
        $ns = New-Object System.Xml.XmlNamespaceManager($doc.NameTable)
        $ns.AddNamespace('t', 'http://schemas.microsoft.com/windows/2004/02/mit/task')
        $doc.SelectSingleNode('/t:Task/t:Settings/t:Enabled', $ns).InnerText = 'false'
        $restore = Join-Path $script:Svc.Work 'task-restore.xml'
        [System.IO.File]::WriteAllText($restore, '<?xml version="1.0" encoding="UTF-16"?>' + "`r`n" + $doc.DocumentElement.OuterXml, [System.Text.Encoding]::Unicode)
    } catch {
        return "the saved task definition could not be prepared: $($_.Exception.Message)"
    }
    $r = Invoke-Schtasks @('/Create', '/TN', (Get-ServiceTaskName), '/XML', $restore, '/F')
    if ($r.ExitCode -ne 0) { return "schtasks /Create exited with $($r.ExitCode): $($r.Output)" }
    return $null
}

function Invoke-ServiceRecovery {
    # Put the saved definition back and resume only previously enabled
    # supervision, using native Task Scheduler operations. Runs at most once.
    # Returns $false when recovery could not complete.
    if (-not $script:Svc -or -not $script:Svc.Stopped -or $script:Svc.Done -or $script:Svc.RecoveryRan) { return $true }
    $script:Svc.RecoveryRan = $true
    $name = Get-ServiceTaskName
    Write-Host ""
    Write-Warn "Restoring the Conductor service registration after the failed upgrade..."
    $ok = $true
    $current = $null
    $registered = $true
    $disabledConfirmed = $false
    try {
        $xml = Get-ServiceTaskXml
        if ($xml) {
            $current = Read-ServiceTaskDefinition $xml
        } else {
            $registered = $false
            try {
                $count = Get-ServiceTaskInstanceCount -IncludeUnregistered
                if ($count -ne 0) { throw 'the removed task still has running instances' }
                $disabledConfirmed = $true
            } catch {
                Write-Warn "Could not confirm the absent service stopped: $($_.Exception.Message). Not restoring or re-enabling it."
                $ok = $false
            }
        }
    } catch { $current = $null }
    $changed = $script:Svc.RefreshAttempted -or (-not $current) -or
        -not (Test-SameServicePath $current.Interpreter $script:Svc.Interpreter) -or
        -not (Test-SameServicePath $current.Home $script:Svc.Home)
    if ($registered) {
        $problem = Stop-ServiceTask
        if ($problem) {
            Write-Warn "Could not confirm the service stopped: $problem. Not restoring or re-enabling it."
            $ok = $false
        } else {
            $disabledConfirmed = $true
        }
    }
    if ($ok -and $changed) {
        $problem = Restore-ServiceTaskDefinition
        if ($problem) {
            Write-Warn "Could not restore the saved task definition: $problem"
            $ok = $false
            $disabledConfirmed = $false
        } else {
            Write-Ok "Restored the saved '$name' task definition"
        }
    }
    if ($ok -and $script:Svc.Enabled) {
        if (-not (Test-ServiceEnvironment $script:Svc.Interpreter)) {
            Write-Warn "Not restarting the Conductor service: its environment ($($script:Svc.Interpreter)) is missing or cannot import its startup dependencies, and enabling it would start a restart loop."
            $ok = $false
        } else {
            $enable = Invoke-Schtasks @('/Change', '/TN', $name, '/ENABLE')
            $run = $null
            if ($enable.ExitCode -eq 0) { $run = Invoke-Schtasks @('/Run', '/TN', $name) }
            if ($enable.ExitCode -ne 0 -or $run.ExitCode -ne 0) {
                $failed = if ($enable.ExitCode -ne 0) { $enable } else { $run }
                Write-Warn "Could not re-enable the Conductor service (exit code $($failed.ExitCode)): $($failed.Output)"
                $problem = Stop-ServiceTask
                $disabledConfirmed = -not $problem
                if ($problem) { Write-Warn "Could not confirm compensating shutdown: $problem" }
                $ok = $false
            } else {
                Write-Ok "Re-enabled and restarted the Conductor service ($($script:Svc.Interpreter))"
            }
        }
    } elseif ($ok) {
        Write-Info "The Conductor service was stopped before the upgrade and remains disabled."
    }
    if ($ok) {
        Remove-Item -LiteralPath $script:Svc.Work -Recurse -Force -ErrorAction SilentlyContinue
        $script:Svc.Work = $null
        return $true
    }
    if ($disabledConfirmed) {
        Write-Warn "Service recovery could not complete; the Conductor service is left disabled and stopped."
    } else {
        Write-Warn "Service recovery could not complete; the Conductor service state is unknown and it may still be enabled or running."
    }
    if ($script:Svc.Work) {
        Write-Warn "Recovery artifacts were kept in $($script:Svc.Work) (task.xml, registration.txt)."
    }
    Write-Host "  Once Conductor runs again (re-run this installer if needed), restore it with:"
    Write-Host ""
    Write-Host ("      `$env:CONDUCTOR_HOME = '{0}'" -f ($script:Svc.Home -replace "'", "''")) -ForegroundColor Cyan
    if ($script:Svc.Enabled) {
        Write-Host '      conductor service install' -ForegroundColor Cyan
    } else {
        Write-Host '      conductor service install --no-start' -ForegroundColor Cyan
    }
    Write-Host ""
    return $false
}

function Restore-RenamedToolDir {
    # Move a renamed-aside install back, but only when nothing has been
    # written in its place; otherwise keep it and say where it is. It may be
    # the only recoverable installation.
    param([string]$RenamedAside)
    if (-not $RenamedAside -or -not (Test-Path -LiteralPath $RenamedAside)) { return }
    $original = $RenamedAside -replace '\.old-\d+$', ''
    if ($original -eq $RenamedAside) { return }
    if (Test-Path -LiteralPath $original) {
        Write-Warn "The previous install was kept at $RenamedAside; it was not moved back because $original now holds a partial install."
        Write-Info "Re-run the installer, or replace $original with it once nothing has it open."
        return
    }
    try {
        Move-Item -LiteralPath $RenamedAside -Destination $original -ErrorAction Stop
        Write-Ok "Moved the previous install back to $original"
    } catch {
        Write-Warn "Could not move the previous install back from ${RenamedAside}: $($_.Exception.Message)"
        Write-Info "Move it back to $original manually once nothing has it open."
    }
}

function Wait-InstallChild {
    # Never restore the service while `uv tool install` is still rewriting
    # the environment underneath it.
    $child = $script:InstallChild
    if ($child) {
        try {
            if (-not $child.HasExited) {
                Write-Info "Waiting for the interrupted uv install (PID $($child.Id)) to exit..."
                $child.WaitForExit()
            }
        } catch { }
        $script:InstallChild = $null
    }
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

function Invoke-ConductorInstall {
    # The whole installer. A function (rather than top-level script) so the
    # same code serves `-File`, `irm | iex`, and hermetic tests that load the
    # helpers and replace only the native boundaries.
    param(
        [string]$Source,
        [switch]$AutoStop,
        [switch]$Force,
        [switch]$SkipPathUpdate,
        [string]$Extras,
        [switch]$NoPreserveExtras
    )

    $Repo      = 'microsoft/conductor'
    $GitHubApi = "https://api.github.com/repos/$Repo/releases/latest"
    $GitHubDL  = "https://github.com/$Repo/releases/download"

    Reset-ServiceState
    $script:InstallChild = $null

    Write-Host "`nConductor Installer`n" -ForegroundColor White

    # --- uv ---
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uvCmd) {
        Write-Info "uv not found -- installing..."
        irm https://astral.sh/uv/install.ps1 | iex
        $env:Path = [System.Environment]::GetEnvironmentVariable('Path', 'User') + ';' +
                    [System.Environment]::GetEnvironmentVariable('Path', 'Machine')
        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
        if (-not $uvCmd) {
            Write-Err "uv installation succeeded but 'uv' is not on PATH. Please restart your terminal and retry."
        }
        Write-Ok "uv installed"
    } else {
        Write-Ok "uv found at $($uvCmd.Source)"
    }

    # --- Determine install source ---
    $installSource   = $null  # what we pass to `uv tool install`
    $displayVersion  = $null  # for messages
    $skipConstraints = $false
    $tagName         = $null

    if ($Source) {
        $installSource   = $Source
        $displayVersion  = "(local source)"
        $skipConstraints = $true
        Write-Info "Using local source override: $Source"
    } else {
        Write-Info "Fetching latest release..."
        $headers = @{ Accept = 'application/vnd.github+json' }
        $release = Invoke-RestMethod -Uri $GitHubApi -Headers $headers
        $tagName = $release.tag_name
        if (-not $tagName) {
            Write-Err "Could not determine latest release tag from GitHub API."
        }
        Write-Ok "Latest release: $tagName"
        $installSource  = "git+https://github.com/$Repo.git@$tagName"
        $displayVersion = $tagName
    }

    # --- Extras: carry the existing install's extras forward, plus any requested ---
    #
    # $receiptNow is what is installed; $existingExtras is what we choose to carry.
    # They differ under -NoPreserveExtras, and the up-to-date check below has to
    # compare against the former -- comparing against the latter made the opt-out
    # a no-op, since the switch zeroes it and both sides then match.
    Test-ExtrasKnown $Extras
    $rawExtras = Get-ReceiptExtras
    $receiptReadable = $null -ne $rawExtras
    $receiptNow = Merge-Extras $rawExtras ''
    if (-not $receiptReadable) {
        # Warn and continue rather than aborting: a broken receipt is exactly the
        # state a reinstall is meant to repair, so refusing would remove the
        # remedy. Proceeding silently is how [tui]/[aca] disappear unnoticed.
        Write-Warn "Could not read the existing install's uv receipt; extras cannot be preserved."
        Write-Warn "Re-run with -Extras <a,b> to reinstate any you had."
    }
    $existingExtras = ''
    if (-not $NoPreserveExtras) { $existingExtras = $receiptNow }
    $resolvedExtras = Merge-Extras $existingExtras $Extras
    if ($resolvedExtras) {
        Write-Info "Including extras: $resolvedExtras"
        $installSource = Add-ExtrasToSource $installSource $resolvedExtras
    } elseif ($receiptNow) {
        Write-Info "Dropping extras: $receiptNow"
    }

    # --- Check existing installation (only meaningful for the GitHub-release path) ---
    if (-not $Source) {
        $existingConductor = Get-Command conductor -ErrorAction SilentlyContinue
        if ($existingConductor) {
            $currentVersion = $null
            try {
                $versionOutput = (conductor --version 2>&1) | Out-String
                if ($versionOutput -match '(\d+\.\d+\.\d+[^\s]*)') { $currentVersion = $Matches[1] }
            } catch { }
            if ($currentVersion) {
                $latestVersion = $tagName -replace '^v', ''
                # An already-current version is only a no-op when the extras on
                # disk already match what this run would install: `-Extras tui`
                # (or -NoPreserveExtras) still has work to do, and reporting "up
                # to date" would silently skip it.
                if ($currentVersion -eq $latestVersion -and
                    $resolvedExtras -eq $receiptNow -and $receiptReadable) {
                    Write-Ok "Conductor v$currentVersion is already installed and up to date."
                    Write-Host ""
                    Write-Host "  Run 'conductor --help' to get started."
                    Write-Host ""
                    return
                }
                Write-Info "Upgrading Conductor: v$currentVersion -> $tagName"
            }
        }
    }

    # --- Working temp dir for logs and constraints ---
    # Created before supervision is stopped, and everything from the service
    # shutdown onward runs inside the guarded block below, so every failure --
    # including Write-Err's exit and Ctrl+C -- reaches the same recovery path.
    $tmpDir = Join-Path ([System.IO.Path]::GetTempPath()) "conductor-install-$([guid]::NewGuid().ToString('N').Substring(0,8))"
    New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null

    $constraintsFile = $null
    $renamedAside    = $null
    $installed       = $false
    $completed       = $false
    $uvExitCode      = $null
    $lastStdout      = $null
    $lastStderr      = $null

    try {
        # --- conductor service: inspect, then stop supervision (even under -Force) ---
        Invoke-ServicePreflight
        Stop-ServiceForUpgrade

        # --- Safety: detect other running conductor processes ---
        if (-not $Force) {
            $running = Get-RunningConductorProcesses
            if ($running.Count -gt 0) {
                Write-Warn "Other Conductor processes are running:"
                foreach ($r in $running) {
                    $pathOrName = if ($r.Path) { $r.Path } else { $r.Name }
                    Write-Host ("    * PID {0}: {1}" -f $r.ProcessId, $pathOrName)
                }
                Write-Host ""
                Write-Host "  These can hold file locks that cause the upgrade to fail."
                Write-Host "  Stop them (e.g. 'conductor stop --all' for background dashboards),"
                Write-Host "  re-run with -AutoStop to stop them automatically,"
                Write-Host "  or re-run with -Force to skip this check entirely."
                Write-Host ""

                $shouldStop = $false
                if ($AutoStop) {
                    $shouldStop = $true
                } elseif ([Console]::IsInputRedirected -or -not $Host.UI.RawUI) {
                    # No TTY (irm | iex from a script, CI pipe, etc.) -- refuse to guess.
                    Write-Err "Aborted (other Conductor processes running; re-run with -AutoStop to stop them, or -Force to skip the check)."
                } else {
                    $resp = Read-Host "  Stop them now and continue? [y/N]"
                    if ($resp -match '^(y|yes)$') {
                        $shouldStop = $true
                    } else {
                        Write-Err "Aborted."
                    }
                }

                if ($shouldStop) {
                    Stop-RunningConductorProcesses -Running $running
                }
            }
        }

        # --- Pre-clean stale *.old files in the existing install ---
        $existingTool = Get-ConductorToolDir
        if ($existingTool) {
            $scriptsDir = Join-Path $existingTool 'Scripts'
            Remove-StaleOldFiles -ScriptsDir $scriptsDir
        }

        # --- Constraints (skipped for -Source overrides) ---
        if (-not $skipConstraints -and $tagName) {
            Write-Info "Downloading constraints..."
            $constraintsUrl  = "$GitHubDL/$tagName/constraints.txt"
            $checksumUrl     = "$GitHubDL/$tagName/constraints.txt.sha256"
            $constraintsFile = Join-Path $tmpDir 'constraints.txt'
            $checksumFile    = Join-Path $tmpDir 'constraints.txt.sha256'
            try {
                Invoke-WebRequest -Uri $constraintsUrl -OutFile $constraintsFile -UseBasicParsing
                Invoke-WebRequest -Uri $checksumUrl    -OutFile $checksumFile    -UseBasicParsing

                Write-Info "Verifying checksum..."
                $expectedHash = (Get-Content $checksumFile -Raw).Trim().Split(' ')[0]
                $actualHash = (Get-FileHash -Path $constraintsFile -Algorithm SHA256).Hash.ToLower()
                if ($actualHash -ne $expectedHash) {
                    Write-Err "Checksum verification failed for constraints.txt (expected $expectedHash, got $actualHash)"
                }
                Write-Ok "Checksum verified"
            } catch {
                Write-Warn "Could not download/verify constraints; installing without."
                $constraintsFile = $null
            }
        }

        # --- Install with retries + rename-fallback ---
        $delays = @(2, 5, 10)
        Write-Info "Installing Conductor $displayVersion..."
        Write-IndexOverrideInfo
        Write-PythonSelectionInfo
        $networkBlocked = $false
        $gitHostFailure = $false
        $lockFallbackTried = $false
        # Host evidence only; it never changes how uv is invoked.
        $arm64Host = Test-WindowsArm64Host
        for ($attempt = 1; $attempt -le ($delays.Count + 1); $attempt++) {
            if ($attempt -gt 1) {
                $sleep = $delays[[Math]::Min($attempt - 2, $delays.Count - 1)]
                Write-Info "Retrying install (attempt $attempt) after ${sleep}s..."
                Start-Sleep -Seconds $sleep
            }

            $r = Invoke-UvInstall -InstallSource $installSource -ConstraintsFile $constraintsFile -LogDir $tmpDir
            $uvExitCode   = $r.ExitCode
            $lastStdout   = $r.Stdout
            $lastStderr   = $r.Stderr
            if ($uvExitCode -eq 0) {
                $installed = $true
                # uv reports an extra it does not recognise as a warning and still
                # exits 0, and this output is only shown on failure -- so without
                # this the run ends in a green checkmark having installed nothing
                # the user asked for.
                foreach ($line in (($lastStdout + $lastStderr) -split "`r?`n")) {
                    if ($line -match 'does not have an extra named') { Write-Warn $line.Trim() }
                }
                break
            }

            $attemptOutput = $lastStderr + $lastStdout

            # If we hit a directory-lock error and we haven't already tried the
            # fallback, rename the tool dir aside before the next retry. The guard
            # tracks the *attempt*, not its result: Move-ConductorToolDirAside
            # returns $null when there is no existing tool dir (a fresh install),
            # so guarding on $renamedAside would keep this branch firing every
            # iteration and starve the classifier below.
            if (-not $lockFallbackTried -and (Test-LockError -Output $attemptOutput)) {
                $lockFallbackTried = $true
                Write-Warn "Install blocked by a file lock; renaming the existing tool dir aside and retrying..."
                $renamedAside = Move-ConductorToolDirAside
                if ($renamedAside) {
                    Write-Ok "Moved existing install to $renamedAside"
                    # Sweep again in case there's a parallel APPDATA copy
                    $existingTool2 = Get-ConductorToolDir
                    if ($existingTool2) {
                        Remove-StaleOldFiles -ScriptsDir (Join-Path $existingTool2 'Scripts')
                    }
                } else {
                    Write-Warn "No existing tool dir to rename; the lock is elsewhere. Retrying anyway."
                }
                continue
            }

            # A definitively blocked index does not heal on a retry -- uv has
            # already exhausted its own retries by this point. Backing off three
            # more times just delays the only message that helps, so stop and
            # explain instead. Connection-level failures are deliberately
            # excluded: a VPN blip really can heal, and cutting the schedule
            # short for one would trade a working install for a faster wrong
            # answer. A git failure is excluded too, since uv does not retry git
            # fetches internally, so a retry there is genuinely useful.
            if (Test-DefinitiveIndexBlock -Output $attemptOutput) {
                $networkBlocked = $true
                break
            }
            # Not conclusive yet -- remember what this attempt looked like so the
            # post-loop classification can explain whatever the run finally
            # failed on.
            $networkBlocked = Test-NetworkBlockError -Output $attemptOutput
            $gitHostFailure = Test-GitHostFailure -Output $attemptOutput

            # On Windows ARM64, a dependency that could not be compiled because
            # Rust is missing fails identically on every retry. Any other build
            # failure keeps the schedule: it may be a transient download or
            # antivirus problem.
            if ($arm64Host -and -not $networkBlocked -and -not $gitHostFailure) {
                $buildFailure = Get-NativeBuildFailure -Output $attemptOutput
                if ($buildFailure -and $buildFailure.MissingRust) { break }
            }
        }

        if (-not $installed) {
            Write-Host ""
            Write-Host "  -- uv tool install output (exit code $uvExitCode) --" -ForegroundColor Yellow
            $combined = (@($lastStdout, $lastStderr) | Where-Object { $_ } | Out-String).Trim()
            if ($combined) {
                $combined -split "`r?`n" | ForEach-Object { Write-Host "  $_" -ForegroundColor DarkGray }
            } else {
                Write-Host "  (no output captured)" -ForegroundColor DarkGray
            }

            # Printed before any early exit below, so a user whose install was
            # renamed aside is always told where it went. It is not deleted: the
            # cleanup below moves it back when nothing was written in its place.
            if ($renamedAside) {
                Write-Host ""
                Write-Info "The previous install was moved to: $renamedAside"
            }

            if ($networkBlocked) {
                Write-IndexGuidance
                Write-Err "uv tool install failed: could not reach the package index"
            }

            if ($gitHostFailure) {
                Write-GitHostGuidance
                Write-Err "uv tool install failed: could not reach github.com"
            }

            # Diagnosed from the final attempt only, so an earlier, different
            # failure cannot produce this advice.
            if ($arm64Host) {
                $finalOutput = $lastStderr + $lastStdout
                $buildFailure = Get-NativeBuildFailure -Output $finalOutput
                if ($buildFailure) {
                    if (Test-LockError -Output $finalOutput) {
                        Write-Info "Check permissions on the reported path and close processes holding it open."
                        Write-Info "Use Task Manager or 'Get-Process conductor' to check for running Conductor processes."
                    }
                    Write-Arm64BuildGuidance -Packages $buildFailure.Packages -TargetsArm64:(Test-OutputTargetsArm64 -Output $finalOutput)
                    Write-Err "uv tool install failed: $($buildFailure.Packages -join ', ') could not be built from source on Windows ARM64"
                }
            }

            Write-Host ""
            Write-Info "Install failed."
            Write-Info "If the error mentions 'Access is denied' or 'failed to remove directory':"
            Write-Info "  * Stop any running Conductor processes (try Task Manager or 'Get-Process conductor')"
            Write-Info "  * Windows Defender may be scanning the install directory. Try an exclusion:"
            Write-Info "      Add-MpPreference -ExclusionPath `"`$env:LOCALAPPDATA\uv`""
            Write-Host ""
            Write-Err "uv tool install failed"
        }

        Write-Ok "Conductor $displayVersion installed"

        # --- Update PATH for new shells ---
        if ($SkipPathUpdate) {
            Write-Info "Skipping shell PATH update (CONDUCTOR_INSTALL_SKIP_PATH_UPDATE=1)."
        } else {
            Write-Info "Ensuring conductor is on PATH for new shells..."
            try {
                & uv tool update-shell 2>&1 | Out-Null
                if ($global:LASTEXITCODE -eq 0) {
                    Write-Ok "PATH updated (restart your terminal to pick up the change)"
                } else {
                    Write-Warn "Could not update user PATH automatically. Run 'uv tool update-shell' manually."
                }
            } catch {
                Write-Warn "Could not update user PATH automatically. Run 'uv tool update-shell' manually."
            }
        }

        # --- Verify ---
        $verified = Get-NewShellConductorVersion
        if ($verified) {
            Write-Ok "Verified: conductor $verified responds correctly"
        } else {
            Write-Warn "Could not run conductor --version after install (PATH may need a fresh shell)."
        }

        # --- conductor service: re-register through the new environment ---
        Invoke-ServiceFinalize

        # --- Best-effort cleanup of the renamed-aside dir ---
        # Only now: until the service is re-registered it may be the only
        # recoverable installation.
        if ($renamedAside -and (Test-Path -LiteralPath $renamedAside)) {
            try {
                Remove-Item -LiteralPath $renamedAside -Recurse -Force -ErrorAction Stop
                Write-Ok "Cleaned up old install dir"
            } catch {
                Write-Warn "Old install dir kept at $renamedAside (delete manually once unlocked)."
            }
        }

        Write-Host ""
        Write-Host "  Run 'conductor --help' to get started."
        Write-Host "  Run 'conductor update' to check for future updates."
        Write-Host ""
        $completed = $true
    } finally {
        if (-not $completed) {
            Wait-InstallChild
            Restore-RenamedToolDir $renamedAside
            [void](Invoke-ServiceRecovery)
        }
        Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
    }
}

Invoke-ConductorInstall -Source $Source -AutoStop:$AutoStop -Force:$Force `
    -SkipPathUpdate:$SkipPathUpdate -Extras $Extras -NoPreserveExtras:$NoPreserveExtras
