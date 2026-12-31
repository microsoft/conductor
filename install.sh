#!/bin/sh
# Conductor installer for macOS and Linux
# Usage: curl -sSfL https://aka.ms/conductor/install.sh | sh
#
# This script:
#   1. Checks for uv (installs it if missing)
#   2. Fetches the latest Conductor release from GitHub (or uses --source override)
#   3. Downloads and verifies the constraints file (SHA-256)
#   4. Installs Conductor via uv tool install with pinned dependencies
#   5. Stops a registered `conductor service` supervisor before the upgrade
#      and re-registers it with the new environment afterwards (restoring
#      it if anything fails); see "conductor service across the upgrade"
#   6. On native Apple Silicon macOS 27+, uses the release wheel (no git
#      required) and stages the optional notarized Apple helper before restart.
#
#   --release vX.Y.Z     Install an exact GitHub release, including a rollback
#                       or prerelease (e.g. v0.2.0-beta.1). Reinstalls even
#                       when current, to repair a missing or damaged helper.
#
# Private / mirrored package index:
#   uv resolves Conductor's dependencies from https://pypi.org/simple by
#   default. On networks that block the public index, export UV_DEFAULT_INDEX
#   (uv's own setting — this script does not need a Conductor-specific flag)
#   before running the installer:
#
#       export UV_DEFAULT_INDEX="internal=https://<your-index-host>/simple/"
#
#   uv does NOT read pip's configuration, so `pip config set global.index-url`
#   alone has no effect here.
#
# Test hooks (used by tests/integration/test_install_scripts.py):
#   --source <path-or-url>    OR   $CONDUCTOR_INSTALL_SOURCE
#       Install from this source (wheel path, directory, or git+ URL) instead
#       of the latest GitHub release. Skips constraints download.
#   --auto-stop               OR   $CONDUCTOR_INSTALL_AUTO_STOP=1
#       If other conductor processes are running, stop them and continue
#       without prompting. Without this flag, the script prompts when a TTY
#       is available, or aborts when running non-interactively.
#   --force                   OR   $CONDUCTOR_INSTALL_FORCE=1
#       Skip the running-process check entirely. It does not skip the
#       `conductor service` checks: a registration for another Conductor home,
#       or one that cannot be read, still stops the upgrade.
#   --skip-path-update        OR   $CONDUCTOR_INSTALL_SKIP_PATH_UPDATE=1
#       Skip the `uv tool update-shell` step so the install never edits the
#       user's shell profiles (.zshenv/.bashrc/…). The install-script tests
#       install into a throwaway UV_TOOL_BIN_DIR that must never leak into the
#       real environment (note: `uv tool update-shell` intentionally modifies
#       the shell and so ignores UV_NO_MODIFY_PATH).
#   --extras <a,b>            OR   $CONDUCTOR_INSTALL_EXTRAS
#       Comma-separated optional extras to install (tui, aca,
#       claude-agent-sdk, pricing, service). These are *added to* the extras already recorded
#       in the existing install's uv receipt, which are preserved
#       automatically -- `uv tool install --force` rewrites the tool's whole
#       requirement set, so an upgrade that named no extras used to silently
#       uninstall `[tui]`/`[aca]` (issue #441).
#   --no-preserve-extras      OR   $CONDUCTOR_INSTALL_NO_PRESERVE_EXTRAS=1
#       Do not carry the existing install's extras forward. Use this to drop
#       back to a bare install.

set -eu

REPO="microsoft/conductor"
GITHUB_API="https://api.github.com/repos/${REPO}/releases/latest"
GITHUB_DL="https://github.com/${REPO}/releases/download"

# ---------------------------------------------------------------------------
# Argument + env parsing
# ---------------------------------------------------------------------------

SOURCE="${CONDUCTOR_INSTALL_SOURCE:-}"
RELEASE=""
AUTO_STOP="${CONDUCTOR_INSTALL_AUTO_STOP:-0}"
FORCE_FLAG="${CONDUCTOR_INSTALL_FORCE:-0}"
SKIP_PATH_UPDATE="${CONDUCTOR_INSTALL_SKIP_PATH_UPDATE:-0}"
EXTRAS="${CONDUCTOR_INSTALL_EXTRAS:-}"
NO_PRESERVE_EXTRAS="${CONDUCTOR_INSTALL_NO_PRESERVE_EXTRAS:-0}"

# Set by uv_install_with_retry: `network` or `other`. Declared here so the
# script stays safe under `set -u` if the install is never attempted.
INSTALL_FAILURE_KIND="other"

while [ $# -gt 0 ]; do
    case "$1" in
        --source)           SOURCE="$2"; shift 2 ;;
        --source=*)         SOURCE="${1#--source=}"; shift ;;
        --release)          RELEASE="${2:?--release requires a tag such as v0.2.0}"; shift 2 ;;
        --release=*)        RELEASE="${1#--release=}"; : "${RELEASE:?--release requires a tag}"; shift ;;
        --auto-stop)        AUTO_STOP=1; shift ;;
        --force)            FORCE_FLAG=1; shift ;;
        --skip-path-update) SKIP_PATH_UPDATE=1; shift ;;
        --extras)           EXTRAS="$2"; shift 2 ;;
        --extras=*)         EXTRAS="${1#--extras=}"; shift ;;
        --no-preserve-extras) NO_PRESERVE_EXTRAS=1; shift ;;
        *) shift ;;
    esac
done

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

info()    { printf '  \033[1;34m→\033[0m %s\n' "$1"; }
success() { printf '  \033[1;32m✓\033[0m %s\n' "$1"; }
warn()    { printf '  \033[1;33m!\033[0m %s\n' "$1" >&2; }
error()   { printf '  \033[1;31m✗\033[0m %s\n' "$1" >&2; exit 1; }

need_cmd() {
    command -v "$1" > /dev/null 2>&1
}

download() {
    url="$1"
    dest="$2"
    if need_cmd curl; then
        curl -sSfL -o "$dest" "$url"
    elif need_cmd wget; then
        wget -qO "$dest" "$url"
    else
        error "Neither curl nor wget found. Please install one and retry."
    fi
}

download_stdout() {
    url="$1"
    if need_cmd curl; then
        curl -sSfL "$url"
    elif need_cmd wget; then
        wget -qO- "$url"
    else
        error "Neither curl nor wget found. Please install one and retry."
    fi
}

verify_checksum() {
    file="$1"
    expected="$2"
    if need_cmd sha256sum; then
        actual=$(sha256sum "$file" | cut -d' ' -f1)
    elif need_cmd shasum; then
        actual=$(shasum -a 256 "$file" | cut -d' ' -f1)
    else
        info "Warning: cannot verify checksum (sha256sum/shasum not found), skipping"
        return 0
    fi
    if [ "$actual" != "$expected" ]; then
        error "Checksum verification failed for constraints.txt (expected ${expected}, got ${actual})"
    fi
}

# Find other running conductor processes (excluding self + ancestors).
# Outputs lines: "PID COMMAND"
find_running_conductor() {
    self_pid=$$
    parent_pid=$(ps -o ppid= -p "$self_pid" 2>/dev/null | tr -d ' ' || echo '')
    # Match the conductor entrypoint (binary or `python -m conductor`).
    ps -axo pid=,command= 2>/dev/null | awk -v self="$self_pid" -v parent="$parent_pid" '
        $1 == self || $1 == parent { next }
        {
            cmd = $0
            sub(/^[ \t]*[0-9]+[ \t]+/, "", cmd)
            base = cmd
            sub(/[ \t].*$/, "", base)
            n = split(base, parts, "/")
            leaf = parts[n]
            if (leaf == "conductor" || leaf ~ /^conductor[._-]/) { print $1, cmd; next }
            if (leaf ~ /python/ && cmd ~ /[ \t]-m[ \t]+conductor/) { print $1, cmd; next }
        }
    '
}

# Stop running Conductor processes before upgrading (issue #711).
# Tries `conductor stop --all --yes` first, which gives workflows that support
# it a chance to shut down gracefully. Whatever is still running afterwards is
# signalled directly; that is best-effort and can leave child processes behind.
stop_running_conductor() {
    _initial="$1"
    _exe=""
    if _exe=$(fresh_conductor_exe 2>/dev/null); then
        :
    elif need_cmd conductor; then
        _exe=$(command -v conductor)
    fi

    if [ -n "$_exe" ]; then
        info "Stopping running Conductor workflows via 'conductor stop --all --yes'…"
        _out=$("$_exe" stop --all --yes </dev/null 2>&1) && _rc=0 || _rc=$?
        # Retry without --yes only for a CLI that predates the option.
        if [ "$_rc" -eq 2 ] && printf '%s\n' "$_out" | grep -q 'No such option.*yes'; then
            _out=$("$_exe" stop --all </dev/null 2>&1) && _rc=0 || _rc=$?
        fi
        if [ "$_rc" -eq 0 ]; then
            success "Stopped running Conductor workflows"
        else
            warn "'${_exe} stop --all' exited with status ${_rc}; falling back to direct signal."
            printf '%s\n' "$_out" | tail -n 20 >&2
        fi
        _remaining=$(find_running_conductor || true)
    else
        warn "No conductor executable found; stopping processes directly."
        _remaining="$_initial"
    fi

    if [ -n "$_remaining" ]; then
        printf '%s\n' "$_remaining" | while IFS= read -r line; do
            pid=$(printf '%s' "$line" | awk '{print $1}')
            if kill "$pid" 2>/dev/null; then
                success "Stopped PID ${pid}"
            else
                warn "Could not stop PID ${pid}"
            fi
        done
        sleep 1
    fi
}

# Report the package index uv will resolve against, if the environment
# overrides the default. uv reads UV_DEFAULT_INDEX (current) and UV_INDEX_URL
# (deprecated but still honored); it does NOT read pip's configuration.
# Printing it makes "did my override actually apply?" answerable from the
# install log alone. Any userinfo is stripped first: an index URL is a
# documented place to put credentials, and this line reaches the terminal
# and every CI log that captures the installer.
redact_url_credentials() {
    printf '%s' "$1" | sed 's#://[^/@]*@#://***@#'
}

report_index_override() {
    if [ -n "${UV_DEFAULT_INDEX:-}" ]; then
        info "Package index (UV_DEFAULT_INDEX): $(redact_url_credentials "$UV_DEFAULT_INDEX")"
    elif [ -n "${UV_INDEX_URL:-}" ]; then
        info "Package index (UV_INDEX_URL): $(redact_url_credentials "$UV_INDEX_URL")"
    fi
}

# True when uv could not reach the *git remote* it fetches Conductor itself
# from. Checked before the index classifier because uv reports a failed git
# fetch with the same "failed to fetch" wording it uses for the index, and
# the remedies are completely different: no index setting fixes a blocked
# github.com. Must be called in a conditional (it returns non-zero as a
# normal answer).
is_git_host_failure() {
    [ -f "$1" ] || return 1
    LC_ALL=C tr '[:upper:]' '[:lower:]' < "$1" | LC_ALL=C grep -qF 'git operation failed'
}

# True when uv's output looks like the package index was unreachable rather
# than a transient local failure: a blocked/filtered network, an intercepting
# proxy, or a TLS-inspecting middlebox. Deliberately generic — Conductor ships
# no default mirror and makes no assumption about whose network this is.
#
# Every needle names a *failure*, never merely a host. Matching on `pypi.org`
# alone reported an integrity failure ("hash mismatch for
# https://files.pythonhosted.org/...") as an unreachable index, which is the
# worst available answer for a supply-chain signal.
#
# Split into two tiers, because "skip the retries" and "explain the failure"
# need different evidence:
#
#   definitive — uv states it gave up, or the condition is a policy, DNS, or
#                TLS fact that a 2-second backoff cannot change. Safe to stop
#                retrying immediately.
#   transient  — connection-level failures that a retry may genuinely fix (a
#                VPN blip, a reset mid-download). These still produce index
#                guidance if they are what the run *finally* failed on, but
#                they never cut the retry schedule short.
#
# Must be called in a conditional (they return non-zero as a normal answer).
is_definitive_index_block() {
    [ -f "$1" ] || return 1
    is_git_host_failure "$1" && return 1
    LC_ALL=C tr '[:upper:]' '[:lower:]' < "$1" | LC_ALL=C grep -qF \
        -e 'failed to fetch' \
        -e 'request failed after' \
        -e '401 unauthorized' \
        -e '403 forbidden' \
        -e '407 proxy authentication required' \
        -e 'dns error' \
        -e 'invalid peer certificate' \
        -e 'self-signed certificate' \
        -e 'certificate verify failed' \
        -e 'proxyerror' \
        -e 'tls connect error'
}

is_network_block_error() {
    [ -f "$1" ] || return 1
    is_git_host_failure "$1" && return 1
    is_definitive_index_block "$1" && return 0
    LC_ALL=C tr '[:upper:]' '[:lower:]' < "$1" | LC_ALL=C grep -qF \
        -e 'error sending request' \
        -e 'connection refused' \
        -e 'connection reset' \
        -e 'operation timed out'
}

# Run `uv tool install` with retry+backoff. Appends combined stdout+stderr of
# every attempt to LOG_FILE and returns the final exit code. Sets
# INSTALL_FAILURE_KIND to `network`, `git`, or `other` so the caller can print
# guidance that matches the actual failure (sh functions can only return an
# exit status).
#
# Classification reads only the *most recent* attempt, never the accumulated
# log: one transient blip anywhere in a run would otherwise relabel whatever
# the run finally failed on.
uv_install_with_retry() {
    install_source="$1"
    constraints="$2"  # may be empty
    log_file="$3"
    attempt_log="${log_file}.attempt"

    ec=0
    attempt=0
    INSTALL_FAILURE_KIND="other"
    : > "$log_file"

    # A leading 0 makes the first attempt share the loop body without sleeping.
    for d in 0 2 5 10; do
        attempt=$((attempt + 1))
        if [ "$d" != "0" ]; then
            info "Retrying install (attempt ${attempt}) after ${d}s…"
            sleep "$d"
            printf '\n--- attempt %s ---\n' "$attempt" >>"$log_file"
        fi

        set +e
        if [ -n "$constraints" ]; then
            uv tool install --force "$install_source" -c "$constraints" >"$attempt_log" 2>&1
        else
            uv tool install --force "$install_source" >"$attempt_log" 2>&1
        fi
        ec=$?
        set -e
        cat "$attempt_log" >>"$log_file" 2>/dev/null || true

        [ "$ec" -eq 0 ] && return 0

        # A definitively blocked index does not heal on a retry — uv has
        # already exhausted its own retries by this point. Backing off three
        # more times just delays the only message that helps, so stop here and
        # let the caller explain. Connection-level failures are deliberately
        # excluded: a VPN blip really can heal, and cutting the schedule short
        # for one would trade a working install for a faster wrong answer. A
        # git failure is excluded too, since uv does not retry git fetches
        # internally, so a retry there is genuinely useful.
        if is_definitive_index_block "$attempt_log"; then
            INSTALL_FAILURE_KIND="network"
            return "$ec"
        fi
    done

    # The retries are spent. Classify whatever the run *finally* failed on.
    if is_network_block_error "$attempt_log"; then
        INSTALL_FAILURE_KIND="network"
    elif is_git_host_failure "$attempt_log"; then
        INSTALL_FAILURE_KIND="git"
    fi
    return "$ec"
}

# Guidance for a failure that looks like a blocked/unreachable package index.
print_index_guidance() {
    printf '\n  \033[1mA package index this installer needs could not be reached.\033[0m\n\n' >&2
    printf '  The most common cause is a network that blocks direct access to the\n' >&2
    printf '  public Python package index (pypi.org / files.pythonhosted.org).\n' >&2
    printf '  Managed or corporate devices often require all packages to come from\n' >&2
    printf '  an internal mirror.\n\n' >&2
    if [ -n "${UV_DEFAULT_INDEX:-}${UV_INDEX_URL:-}" ]; then
        printf '  An index override is already set (shown above), so uv did not use the\n' >&2
        printf '  public index. Check that the URL is correct and reachable from this\n' >&2
        printf '  machine, and that any credentials it needs are supplied.\n\n' >&2
    else
        printf '  If your organization provides a PyPI mirror or proxy, point uv at it\n' >&2
        printf '  and re-run this installer:\n\n' >&2
        printf '      export UV_DEFAULT_INDEX="internal=https://<your-index-host>/simple/"\n' >&2
        printf '      curl -sSfL https://aka.ms/conductor/install.sh | sh\n\n' >&2
        printf '  Add the same export to your shell profile so future installs and\n' >&2
        printf "  'conductor update --apply' inherit it.\n\n" >&2
        printf "  If pip already works through your organization's mirror, reuse its\n" >&2
        printf '  configured URL without printing credentials into this installer log:\n\n' >&2
        printf '      pip_index="$(pip config get global.index-url 2>/dev/null || true)"\n' >&2
        printf '      if [ -n "$pip_index" ]; then\n' >&2
        printf '          export UV_DEFAULT_INDEX="internal=${pip_index}"\n' >&2
        printf '          curl -sSfL https://aka.ms/conductor/install.sh | sh\n' >&2
        printf '      else\n' >&2
        printf '%s\n' "          printf '%s\\n' 'No pip global.index-url; use the approved mirror URL above.'" >&2
        printf '      fi\n\n' >&2
    fi
    printf '  Notes:\n' >&2
    printf "    * uv does not read pip's configuration. Setting\n" >&2
    printf '      "pip config set global.index-url ..." alone has no effect here.\n' >&2
    printf '    * Ask your IT or platform team for the index URL. Conductor ships no\n' >&2
    printf '      default mirror and never redirects your packages on its own.\n' >&2
    printf '    * For credentials, name the index (the "internal=" prefix above) and\n' >&2
    printf '      set UV_INDEX_INTERNAL_USERNAME / UV_INDEX_INTERNAL_PASSWORD, or\n' >&2
    printf '      embed them in the URL.\n' >&2
    printf '    * If the error mentions a certificate, the network is inspecting TLS.\n' >&2
    printf '      Trust your organization CA via SSL_CERT_FILE, or set UV_SYSTEM_CERTS=1.\n' >&2
    printf '      On uv older than 0.11, use the legacy UV_NATIVE_TLS=1 setting.\n' >&2
    printf '    * If the error mentions a proxy (407), set HTTPS_PROXY / NO_PROXY.\n\n' >&2
    printf '  Details: https://github.com/microsoft/conductor#installing-behind-a-proxy-or-private-package-index\n\n' >&2
}

# Guidance for a failure fetching Conductor's own git repository. Kept
# separate from the index guidance because no index setting can fix it, and
# saying "your package index is blocked" would send the user to configure
# something that is not the problem.
print_git_host_guidance() {
    printf '\n  \033[1mConductor'"'"'s source repository could not be reached.\033[0m\n\n' >&2
    printf '  This installer fetches Conductor itself from github.com. The error\n' >&2
    printf '  above is a git failure, not a package-index failure, so setting\n' >&2
    printf '  UV_DEFAULT_INDEX will not help.\n\n' >&2
    printf '  Check that this machine can reach github.com — including any proxy\n' >&2
    printf '  (HTTPS_PROXY / NO_PROXY) or TLS inspection your network requires.\n\n' >&2
    printf '  Details: https://github.com/microsoft/conductor#installing-behind-a-proxy-or-private-package-index\n\n' >&2
}

# The directory uv keeps tool venvs in, or empty when uv cannot say.
uv_tools_dir() {
    uv tool dir 2>/dev/null | head -n1 || true
}

# Path to the freshly installed conductor entrypoint inside uv's tool
# directory, or non-zero when there is none. Resolved from `uv tool dir`
# rather than PATH so a stale shim earlier on PATH is never mistaken for the
# install that just happened.
fresh_conductor_exe() {
    tools_dir=$(uv_tools_dir)
    [ -n "$tools_dir" ] || return 1
    # uv tool venvs put the entrypoint at <tool_dir>/<pkg>/bin/<exe> on POSIX
    for candidate in "$tools_dir/conductor-cli/bin/conductor" "$tools_dir/conductor/bin/conductor"; do
        if [ -x "$candidate" ]; then
            printf '%s' "$candidate"
            return 0
        fi
    done
    return 1
}

# Run `conductor --version` from the freshly installed location and return the
# version string (or empty on failure).
verify_install() {
    if candidate=$(fresh_conductor_exe); then
        "$candidate" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[^ ]*' | head -1
        return
    fi
    if need_cmd conductor; then
        conductor --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[^ ]*' | head -1
    fi
}

apple_eligible() {
    [ "$(uname -s)" = Darwin ] && [ "$(uname -m)" = arm64 ] || return 1
    _os_version=$(sw_vers -productVersion 2>/dev/null) || return 1
    [ "${_os_version%%.*}" -ge 27 ] 2>/dev/null
}

# Bound optional downloads while supervision is stopped. curl ships with macOS.
install_apple_helper() (
    _exe=$(fresh_conductor_exe) || exit 1
    case "$_exe" in /*) ;; *) exit 1 ;; esac
    _python="${_exe%/*}/python"
    [ -x "$_python" ] || exit 1
    _asset="conductor-apple-darwin-arm64.zip"
    for _file in "$_asset.sha256" "$_asset"; do
        curl -q -sSfL --proto '=https' --max-time 60 --max-filesize 67108864 \
            -o "${tmpdir}/${_file}" "${GITHUB_DL}/${tag_name}/${_file}" || exit 1
    done
    # Only the freshly installed package knows the trusted signing identity.
    "$_python" -I -m conductor.providers._apple.installation "$tmpdir/$_asset" "$tag_name"
)

# Path to the existing install's uv tool receipt, or empty if there isn't one.
# Probes both directory names verify_install knows about, so the two functions
# agree about where the tool lives.
receipt_path() {
    tools_dir=$(uv_tools_dir)
    [ -n "$tools_dir" ] || return 0
    for name in conductor-cli conductor; do
        if [ -f "${tools_dir}/${name}/uv-receipt.toml" ]; then
            printf '%s' "${tools_dir}/${name}/uv-receipt.toml"
            return 0
        fi
    done
}

# Read the extras recorded in the existing install's uv tool receipt.
#
# `uv tool install --force` replaces the tool's entire requirement set, so an
# upgrade that names no extras silently uninstalls `[tui]`/`[aca]` (issue
# #441). The receipt is the only authoritative record of what the current
# install carries; the CLI's `conductor.install_hint` reads the same file to
# build its install hints, so the two must agree.
#
# Flattens newlines (uv may wrap the requirements array), splits the array
# into one requirement object per line, keeps this distribution's entry --
# matched on the whole `name = "conductor-cli"` field, not as a substring, so
# a `conductor-cli-plugin` requirement is not mistaken for it -- and extracts
# its extras. Field order inside the object and additional `uv tool install
# --with` requirements are both tolerated.
# Returns 0 with the extras (possibly empty) when the receipt was understood,
# and non-zero when one exists but could not be read. That distinction is the
# whole point: an unreadable receipt is NOT a bare install, and treating it as
# one rebuilds the tool without the extras it records -- silently causing the
# very data loss this change exists to prevent. `conductor.install_hint`'s
# `read_receipt` draws the same line with `ReceiptContents.readable`.
#
# `-i` on the name match because the Python reader normalises per PEP 503; a
# case-sensitive match here would find nothing for a receipt recording
# `Conductor-CLI` and drop the extras.
receipt_extras() {
    receipt=$(receipt_path)
    [ -n "$receipt" ] || return 0
    [ -r "$receipt" ] || return 1
    flat=$(tr '\n' ' ' < "$receipt") || return 1
    entry=$(printf '%s' "$flat" | tr '}' '\n' \
        | grep -Ei 'name[[:space:]]*=[[:space:]]*"conductor[-_.]cli"' \
        | head -n1) || return 1
    [ -n "$entry" ] || return 1
    printf '%s' "$entry" \
        | sed -n 's/.*extras[[:space:]]*=[[:space:]]*\[\([^]]*\)\].*/\1/p' \
        | tr -d "\"' " \
        || true
}

# Merge comma-separated extras lists, dropping blanks/duplicates and sorting
# so the generated spec is stable between runs (and comparable as a string).
#
# Lower-cases before deduplicating to match `install.ps1`'s Merge-Extras,
# whose Sort-Object -Unique is case-insensitive. Without this the two
# installers disagree, and `--extras TUI` against a recorded `tui` would make
# the up-to-date comparison below never converge.
merge_extras() {
    printf '%s,%s' "$1" "$2" \
        | tr ',' '\n' \
        | tr '[:upper:]' '[:lower:]' \
        | sed 's/^[[:space:]]*//; s/[[:space:]]*$//' \
        | grep -v '^$' \
        | sort -u \
        | tr '\n' ',' \
        | sed 's/,$//' \
        || true
}

# Refuse an extra this package does not declare. uv treats an unknown extra as
# a *warning* and still exits 0, so without this a typo installs nothing and
# reports success -- the same "confident command that does not work" this
# whole change exists to remove.
#
# Split with parameter expansion rather than a `... | while` pipeline: the
# loop body would run in a subshell there, so `error`'s `exit 1` would kill
# only the subshell and the install would carry on with the bad extra.
validate_extras() {
    _rest="$1"
    while [ -n "$_rest" ]; do
        _name="${_rest%%,*}"
        case "$_rest" in
            *,*) _rest="${_rest#*,}" ;;
            *)   _rest="" ;;
        esac
        [ -n "$_name" ] || continue
        _name=$(printf '%s' "$_name" | tr '[:upper:]' '[:lower:]')
        case "$_name" in
            tui|aca|claude-agent-sdk|pricing|service) ;;
            *) error "unknown extra '${_name}' (available: tui, aca, claude-agent-sdk, pricing, service)" ;;
        esac
    done
}

# Wrap an install source in a PEP 508 direct reference carrying the extras.
# uv accepts a git+ URL, a local directory, or a wheel path on the right-hand
# side of the `@`.
apply_extras() {
    if [ -n "$2" ]; then
        printf 'conductor-cli[%s] @ %s' "$2" "$1"
    else
        printf '%s' "$1"
    fi
}

# ---------------------------------------------------------------------------
# `conductor service` across the upgrade (issue #694)
# ---------------------------------------------------------------------------
#
# A registered supervisor runs `<tool-venv>/bin/python -P -m
# conductor.service.daemon`. Replacing that venv underneath it leaves the
# service manager restarting a half-written environment, so the installer owns
# the whole lifecycle: inspect the native registration before changing
# anything, persistently disable and stop it, upgrade, re-register it through
# the new executable, and restore it natively if anything fails on the way.
#
# Nothing here runs the Conductor being replaced: a broken install must stay
# repairable. Definitions are parsed (never executed or eval'd) by a
# short-lived, stdlib-only Python found by uv outside the tool environment.
# Labels, paths, home parsing and escaping mirror
# src/conductor/service/platforms/, which is the contract.
#
# Persistent enablement is the restart-intent signal: `conductor service stop`
# disables the registration, so only a registration that was enabled before
# the upgrade is started again afterwards.

SERVICE_LABEL="com.github.microsoft.conductor.service"
SERVICE_UNIT="conductor-service.service"
SERVICE_STOP_TIMEOUT=30

SVC_KIND=""         # launchd | systemd | empty when this platform has no supported manager
SVC_FOUND=0         # a registration for this Conductor home exists
SVC_ENABLED=""      # 1 | 0, persistent enablement before the upgrade
SVC_DEF=""          # native definition path
SVC_INTERP=""       # interpreter the registration runs
SVC_HOME=""         # Conductor home the registration supervises
SVC_HAS_PATH=0      # the definition captured a PATH
SVC_PATH_ENV=""     # ...and this is it
SVC_PY=""           # stdlib-only parser interpreter
SVC_WORK=""         # recovery snapshot, outside the environment being replaced
SVC_STOPPED=0       # this run disabled supervision; recovery is armed
SVC_DONE=0          # re-registration succeeded; nothing to recover
SVC_RECOVERY_RAN=0
CLEANUP_RAN=0
tmpdir=""

# Single-quote a value for display in a copy-pasteable command.
sh_quote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# The supported per-user manager on this platform, or empty.
service_kind() {
    case "$(uname -s 2>/dev/null || true)" in
        Darwin) printf 'launchd' ;;
        Linux)  printf 'systemd' ;;
        *)      printf '' ;;
    esac
}

# Where LaunchdManager / SystemdManager write the definition.
service_definition_path() {
    case "$SVC_KIND" in
        launchd) printf '%s/Library/LaunchAgents/%s.plist' "$HOME" "$SERVICE_LABEL" ;;
        systemd) printf '%s/systemd/user/%s' "${XDG_CONFIG_HOME:-$HOME/.config}" "$SERVICE_UNIT" ;;
    esac
}

service_launchd_domain() {
    printf 'gui/%s' "$(id -u)"
}

service_launchd_target() {
    printf '%s/%s' "$(service_launchd_domain)" "$SERVICE_LABEL"
}

# Prints 1 when launchd has the job loaded, 0 when it does not; non-zero when
# launchctl could not say.
service_launchd_loaded() {
    launchctl print "$(service_launchd_target)" >/dev/null 2>&1 && _rc=0 || _rc=$?
    case "$_rc" in
        0)   printf '1' ;;
        113) printf '0' ;;
        *)   return 1 ;;
    esac
}

# Prints 1 (enabled) or 0 (disabled) from the persistent override database;
# non-zero when the state is unknown. Mirrors LaunchdManager._enabled.
service_launchd_enabled() {
    _out=$(launchctl print-disabled "$(service_launchd_domain)" 2>/dev/null) || return 1
    _line=$(printf '%s\n' "$_out" | grep -F "\"$SERVICE_LABEL\"" | head -n1 || true)
    if [ -z "$_line" ]; then
        printf '1'
        return 0
    fi
    _value=$(printf '%s\n' "$_line" \
        | sed -n 's/^[[:space:]]*"[^"]*"[[:space:]]*=>[[:space:]]*\([^[:space:]]*\)[[:space:]]*$/\1/p')
    case "$_value" in
        enabled|false) printf '1' ;;
        disabled|true) printf '0' ;;
        *) return 1 ;;
    esac
}

# Prints 1 (enabled) or 0 (disabled); non-zero when systemd could not say
# (for example, no user manager). Mirrors SystemdManager.status.
service_systemd_enabled() {
    _out=$(systemctl --user is-enabled "$SERVICE_UNIT" 2>/dev/null) && _rc=0 || _rc=$?
    _state=$(printf '%s\n' "$_out" | head -n1 | tr -d '[:space:]')
    case "$_state" in
        enabled|enabled-runtime|linked|linked-runtime) _value=1 ;;
        disabled|static|indirect|masked|masked-runtime|generated|transient|alias|not-found) _value=0 ;;
        *) return 1 ;;
    esac
    if [ "$_state" = "not-found" ]; then
        case "$_rc" in 1|4) ;; *) return 1 ;; esac
    else
        case "$_rc" in 0|1) ;; *) return 1 ;; esac
    fi
    printf '%s' "$_value"
}

# Prints 1 while the unit may still be running, 0 once it has stopped.
service_systemd_active() {
    _out=$(systemctl --user is-active "$SERVICE_UNIT" 2>/dev/null) || true
    _state=$(printf '%s\n' "$_out" | head -n1 | tr -d '[:space:]')
    case "$_state" in
        active|activating|reloading|deactivating|refreshing) printf '1' ;;
        inactive|failed|unknown) printf '0' ;;
        *) return 1 ;;
    esac
}

# A system Python outside any virtual environment, used only to parse the
# definition with the standard library.
service_python() {
    _py=$(uv python find --system --no-project --no-python-downloads 2>/dev/null | head -n1) || _py=""
    if [ -z "$_py" ]; then
        # Older uv releases lack some of those flags; `find` never downloads.
        _py=$(uv python find --system 2>/dev/null | head -n1) || _py=""
    fi
    [ -n "$_py" ] && [ -x "$_py" ] || return 1
    printf '%s' "$_py"
}

service_write_parser() {
    cat > "$1" <<'PYEOF'
"""Read a Conductor service definition without executing it (install.sh)."""
import os
import sys


def fail(message):
    sys.stderr.write(message + "\n")
    sys.exit(3)


def home_from_args(items):
    for index, item in enumerate(items):
        if item == "--home" and index + 1 < len(items):
            value = items[index + 1]
            return value if value.strip() else None
        if item.startswith("--home="):
            value = item.split("=", 1)[1]
            return value if value.strip() else None
    return None


def parse_launchd(path):
    import plistlib

    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
    except Exception as exc:
        fail("could not parse %s: %s" % (path, exc))
    if not isinstance(data, dict):
        fail("%s is not a property-list dictionary" % path)
    path_env = None
    env = data.get("EnvironmentVariables")
    if env is not None:
        if not isinstance(env, dict):
            fail("%s has malformed EnvironmentVariables" % path)
        path_env = env.get("PATH")
        if path_env is not None and not isinstance(path_env, str):
            fail("%s has a malformed PATH" % path)
    return data.get("ProgramArguments"), path_env


def parse_systemd(path):
    import shlex

    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except Exception as exc:
        fail("could not read %s: %s" % (path, exc))
    args = None
    path_env = None
    for line in text.splitlines():
        try:
            if args is None and line.startswith("ExecStart="):
                parts = shlex.split(line[len("ExecStart="):], posix=True)
                args = [p.replace("%%", "%").replace("$$", "$") for p in parts]
            elif line.startswith("Environment="):
                for item in shlex.split(line[len("Environment="):], posix=True):
                    if item.startswith("PATH="):
                        path_env = item[len("PATH="):].replace("%%", "%")
        except ValueError as exc:
            fail("could not parse %s: %s" % (path, exc))
    return args, path_env


def main():
    kind, definition, out = sys.argv[1:4]
    if kind == "launchd":
        args, path_env = parse_launchd(definition)
    else:
        args, path_env = parse_systemd(definition)
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        fail("%s has no readable daemon command line" % definition)
    if len(args) < 4 or args[1:4] != ["-P", "-m", "conductor.service.daemon"]:
        fail("%s does not run the Conductor service daemon" % definition)
    if not os.path.isabs(args[0]):
        fail("%s does not name an absolute interpreter" % definition)
    home = home_from_args(args)
    if home is None:
        fail("the Conductor home supervised by %s could not be determined" % definition)
    raw = os.environ.get("CONDUCTOR_HOME")
    base = os.path.expanduser(raw) if raw else os.path.join(os.path.expanduser("~"), ".conductor")
    target = os.path.abspath(base)
    match = os.path.normpath(home) == os.path.normpath(target)

    def write(name, value):
        with open(os.path.join(out, name), "wb") as handle:
            handle.write(os.fsencode(value))

    write("interpreter", args[0])
    write("home", home)
    write("target", target)
    write("match", "1" if match else "0")
    if path_env is not None:
        write("path", path_env)


main()
PYEOF
}

# Parse definition $1 into one file per field under directory $2.
service_parse_definition() {
    mkdir -p "$2"
    rm -f "$2/interpreter" "$2/home" "$2/target" "$2/match" "$2/path"
    service_write_parser "$tmpdir/service-parse.py"
    "$SVC_PY" -I -S "$tmpdir/service-parse.py" "$SVC_KIND" "$1" "$2"
}

service_refuse() {
    printf '\n' >&2
    warn "Could not safely determine the Conductor service registration: $1"
    printf '  Nothing has been stopped or changed. Inspect the registration (%s),\n' "$SVC_DEF" >&2
    printf '  fix or remove it, then re-run the installer. --force does not bypass this\n' >&2
    printf '  check: upgrading underneath a running supervisor leaves it restarting a\n' >&2
    printf '  half-replaced environment.\n\n' >&2
    error "Aborted: the Conductor service registration is indeterminate."
}

service_refuse_foreign() {
    printf '\n' >&2
    warn "The Conductor service registered for this user supervises $1,"
    warn "not the Conductor home this installer is upgrading ($2)."
    printf '  Its supervisor would keep running while its environment is rewritten, so\n' >&2
    printf '  nothing has been stopped or changed. Re-run the installer with that home:\n\n' >&2
    printf '      export CONDUCTOR_HOME=%s\n' "$(sh_quote "$1")" >&2
    printf '      curl -sSfL https://aka.ms/conductor/install.sh | sh\n\n' >&2
    error "Aborted: the Conductor service belongs to another Conductor home (--force does not bypass this)."
}

# Discover the registration and decide whether this upgrade may proceed.
# Runs before anything is changed, and regardless of --force.
service_preflight() {
    SVC_KIND=$(service_kind)
    [ -n "$SVC_KIND" ] || return 0
    SVC_DEF=$(service_definition_path)
    _defdir=$(dirname "$SVC_DEF")
    if [ -d "$_defdir" ] && { [ ! -x "$_defdir" ] || [ ! -r "$_defdir" ]; }; then
        service_refuse "$_defdir could not be inspected (permission denied)"
    fi
    _loaded=0
    if [ "$SVC_KIND" = "launchd" ]; then
        _loaded=$(service_launchd_loaded) || _loaded="unknown"
    fi
    if [ "$_loaded" = "unknown" ]; then
        service_refuse "launchctl could not report whether ${SERVICE_LABEL} is loaded"
    fi
    if [ ! -e "$SVC_DEF" ] && [ ! -L "$SVC_DEF" ]; then
        if [ "$_loaded" = "1" ]; then
            service_refuse "launchd has ${SERVICE_LABEL} loaded but ${SVC_DEF} is missing, so the home it supervises is unknown"
        fi
        if [ "$SVC_KIND" = "systemd" ]; then
            _native=$(systemctl --user show "$SERVICE_UNIT" --property=LoadState --property=ActiveState 2>/dev/null) \
                || service_refuse "systemctl could not inspect the missing unit's native state"
            _load=$(printf '%s\n' "$_native" | sed -n 's/^LoadState=//p')
            _active=$(printf '%s\n' "$_native" | sed -n 's/^ActiveState=//p')
            case "$_load:$_active" in
                not-found:inactive|not-found:failed) ;;
                *) service_refuse "systemd reports ${_load:-unknown}/${_active:-unknown} but ${SVC_DEF} is missing" ;;
            esac
        fi
        info "No Conductor service registration found (${SVC_KIND}); nothing to stop."
        return 0
    fi
    if [ ! -f "$SVC_DEF" ] || [ ! -r "$SVC_DEF" ]; then
        service_refuse "${SVC_DEF} exists but could not be read"
    fi
    SVC_PY=$(service_python) \
        || service_refuse "no Python outside the Conductor environment was found to read ${SVC_DEF} ('uv python find --system' found none)"
    _meta="$tmpdir/service-registration"
    if ! service_parse_definition "$SVC_DEF" "$_meta" 2>"$tmpdir/service-parse.err"; then
        service_refuse "$(cat "$tmpdir/service-parse.err" 2>/dev/null || true)"
    fi
    SVC_INTERP=$(cat "$_meta/interpreter")
    SVC_HOME=$(cat "$_meta/home")
    if [ -f "$_meta/path" ]; then
        SVC_HAS_PATH=1
        SVC_PATH_ENV=$(cat "$_meta/path")
    fi
    if [ "$(cat "$_meta/match")" != "1" ]; then
        service_refuse_foreign "$SVC_HOME" "$(cat "$_meta/target")"
    fi
    case "$SVC_KIND" in
        launchd)
            SVC_ENABLED=$(service_launchd_enabled) \
                || service_refuse "launchctl did not report whether ${SERVICE_LABEL} is enabled"
            ;;
        systemd)
            SVC_ENABLED=$(service_systemd_enabled) \
                || service_refuse "systemctl --user could not report whether ${SERVICE_UNIT} is enabled (is the user manager running?)"
            ;;
    esac
    SVC_FOUND=1
    if [ "$SVC_ENABLED" = "1" ]; then
        info "Found the Conductor service (${SVC_KIND}, enabled) for ${SVC_HOME}"
    else
        info "Found the Conductor service (${SVC_KIND}, stopped and disabled) for ${SVC_HOME}"
    fi
}

# Wait until the manager reports the supervisor gone.
service_confirm_stopped() {
    _waited=0
    while :; do
        case "$SVC_KIND" in
            launchd) _state=$(service_launchd_loaded) || return 1 ;;
            systemd) _state=$(service_systemd_active) || return 1 ;;
            *) return 1 ;;
        esac
        [ "$_state" = "0" ] && return 0
        [ "$_waited" -ge "$SERVICE_STOP_TIMEOUT" ] && return 1
        sleep 1
        _waited=$((_waited + 1))
    done
}

# Persistently disable and stop supervision, ignoring failures; used by both
# the pre-upgrade stop and recovery. Returns non-zero unless confirmed stopped.
service_disable_and_stop() {
    : > "$tmpdir/service-stop.log"
    case "$SVC_KIND" in
        launchd)
            launchctl disable "$(service_launchd_target)" >>"$tmpdir/service-stop.log" 2>&1 || return 1
            _loaded=$(service_launchd_loaded) || return 1
            if [ "$_loaded" = "1" ]; then
                launchctl bootout "$(service_launchd_target)" >>"$tmpdir/service-stop.log" 2>&1 || true
            fi
            ;;
        systemd)
            systemctl --user disable --now "$SERVICE_UNIT" >>"$tmpdir/service-stop.log" 2>&1 || return 1
            ;;
        *) return 1 ;;
    esac
    service_confirm_stopped || return 1
    case "$SVC_KIND" in
        launchd) _enabled=$(service_launchd_enabled) || return 1 ;;
        systemd) _enabled=$(service_systemd_enabled) || return 1 ;;
    esac
    [ "$_enabled" = "0" ]
}

# Snapshot the registration, arm recovery, then stop supervision.
service_stop_for_upgrade() {
    [ "$SVC_FOUND" = "1" ] || return 0
    SVC_WORK=$(mktemp -d "${TMPDIR:-/tmp}/conductor-service-recovery.XXXXXX") \
        || error "Could not create a directory for the service recovery snapshot; nothing has been stopped."
    if ! cp -p "$SVC_DEF" "$SVC_WORK/definition"; then
        rm -rf "$SVC_WORK"
        SVC_WORK=""
        error "Could not snapshot ${SVC_DEF}; nothing has been stopped."
    fi
    {
        printf 'manager=%s\n' "$SVC_KIND"
        printf 'definition=%s\n' "$SVC_DEF"
        printf 'enabled=%s\n' "$SVC_ENABLED"
        printf 'interpreter=%s\n' "$SVC_INTERP"
        printf 'home=%s\n' "$SVC_HOME"
    } > "$SVC_WORK/registration.txt"
    # Armed before the first change, so a failure from here on restores it.
    SVC_STOPPED=1
    info "Stopping the Conductor service for the upgrade…"
    if ! service_disable_and_stop; then
        sed 's/^/  /' "$tmpdir/service-stop.log" >&2 2>/dev/null || true
        error "Could not confirm the Conductor service stopped within ${SERVICE_STOP_TIMEOUT}s; not upgrading underneath it."
    fi
    success "Stopped and disabled the Conductor service (monitor runs were left running)"
}

# True when the registered environment can still run the daemon. Guards every
# re-enable, so recovery never turns a broken environment into a restart loop.
service_env_usable() {
    [ -n "$1" ] && [ -x "$1" ] || return 1
    "$1" -P -c 'import conductor.service.daemon, conductor.service.adapter, conductor.service.lock; from conductor.service.config import parse_config; from pathlib import Path; parse_config("monitors: {}", Path("service.yaml"))' >/dev/null 2>&1
}

# Same file, tolerating a symlinked or differently spelled directory.
service_same_interpreter() {
    [ "$1" = "$2" ] && return 0
    [ "$(basename "$1")" = "$(basename "$2")" ] || return 1
    _a=$(cd -P "$(dirname "$1")" 2>/dev/null && pwd) || return 1
    _b=$(cd -P "$(dirname "$2")" 2>/dev/null && pwd) || return 1
    [ "$_a" = "$_b" ]
}

# Run the new executable's `service install` against the registration's home,
# with the PATH the registration captured (or none, if it captured none).
service_run_refresh() {
    _exe="$1"
    shift
    if [ "$SVC_HAS_PATH" = "1" ]; then
        CONDUCTOR_HOME="$SVC_HOME" PATH="$SVC_PATH_ENV" "$_exe" service install "$@"
    else
        (
            unset PATH
            CONDUCTOR_HOME="$SVC_HOME" "$_exe" service install "$@"
        )
    fi
}

# Confirm natively that the registration now runs interpreter $1 with
# persistent enablement $2.
service_verify_refreshed() {
    _meta="$tmpdir/service-refreshed"
    if ! service_parse_definition "$SVC_DEF" "$_meta" 2>"$tmpdir/service-parse.err"; then
        warn "$(cat "$tmpdir/service-parse.err" 2>/dev/null || true)"
        return 1
    fi
    if [ "$(cat "$_meta/match")" != "1" ]; then
        warn "The refreshed registration supervises $(cat "$_meta/home"), not ${SVC_HOME}."
        return 1
    fi
    _interp=$(cat "$_meta/interpreter")
    if ! service_same_interpreter "$_interp" "$1"; then
        warn "The refreshed registration runs ${_interp}, not ${1}."
        return 1
    fi
    case "$SVC_KIND" in
        launchd) _enabled=$(service_launchd_enabled) || _enabled="unknown" ;;
        systemd) _enabled=$(service_systemd_enabled) || _enabled="unknown" ;;
    esac
    if [ "$_enabled" != "$2" ]; then
        warn "The refreshed registration's enablement is ${_enabled}, expected $([ "$2" = 1 ] && echo enabled || echo disabled)."
        return 1
    fi
}

# Re-register the service through the verified new executable.
service_finalize() {
    [ "$SVC_STOPPED" = "1" ] || return 0
    _exe=$(fresh_conductor_exe) \
        || error "Could not find the newly installed conductor under '$(uv_tools_dir)'; the Conductor service cannot be re-registered."
    "$_exe" --version >/dev/null 2>&1 \
        || error "The newly installed ${_exe} does not run ('conductor --version' failed); the Conductor service cannot be re-registered."
    _new_interp="$(dirname "$(dirname "$_exe")")/bin/python"
    _has_service=0
    _has_no_start=0
    if COLUMNS=200 "$_exe" service install --help >"$tmpdir/service-help.txt" 2>&1; then
        _has_service=1
        if "$SVC_PY" -I -S -c 'import re, sys; print(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", open(sys.argv[1]).read()))' "$tmpdir/service-help.txt" | grep -q -e '--no-start'; then
            _has_no_start=1
        fi
    fi
    if [ "$_has_service" != "1" ]; then
        error "The installed Conductor has no 'conductor service install' command, so the Conductor service cannot be re-registered with it. Install a release with service support."
    fi
    if [ "$SVC_ENABLED" = "1" ]; then
        info "Re-registering and restarting the Conductor service with ${_new_interp}…"
        service_run_refresh "$_exe" \
            || error "'conductor service install' failed; the Conductor service could not be re-registered."
        service_verify_refreshed "$_new_interp" 1 \
            || error "Could not confirm the re-registered Conductor service."
        success "Restarted the Conductor service with the upgraded environment"
    elif [ "$_has_no_start" = "1" ]; then
        info "Refreshing the stopped Conductor service registration with ${_new_interp} (it stays disabled)…"
        service_run_refresh "$_exe" --no-start \
            || error "'conductor service install --no-start' failed; the Conductor service registration could not be refreshed."
        service_verify_refreshed "$_new_interp" 0 \
            || error "Could not confirm the refreshed Conductor service registration."
        success "Refreshed the Conductor service registration; it remains stopped and disabled"
    elif service_same_interpreter "$SVC_INTERP" "$_new_interp"; then
        success "The stopped Conductor service already runs ${_new_interp}; no interpreter refresh is needed and it remains disabled and unchanged"
    else
        error "The installed Conductor lacks 'conductor service install --no-start', and the stopped service still points at ${SVC_INTERP}, not ${_new_interp}. It was left disabled rather than started. Upgrade to a release with --no-start and re-run the installer, or run 'conductor service install' to re-register and start it."
    fi
    SVC_DONE=1
    rm -rf "$SVC_WORK"
    SVC_WORK=""
}

# Put the saved definition back and resume only previously enabled
# supervision, using native manager operations. Runs at most once.
service_recover() {
    [ "$SVC_STOPPED" = "1" ] && [ "$SVC_DONE" != "1" ] && [ "$SVC_RECOVERY_RAN" != "1" ] || return 0
    SVC_RECOVERY_RAN=1
    printf '\n' >&2
    warn "Restoring the Conductor service registration after the failed upgrade…"
    _ok=1
    _shutdown=1
    if ! service_disable_and_stop; then
        warn "Could not confirm shutdown; supervision may still be running. Not restoring or re-enabling the registration."
        _ok=0
        _shutdown=0
    fi
    if [ "$_shutdown" != "1" ]; then
        :
    elif [ -z "$SVC_WORK" ] || [ ! -f "$SVC_WORK/definition" ]; then
        warn "The saved service definition is missing."
        _ok=0
    elif ! cmp -s "$SVC_WORK/definition" "$SVC_DEF" 2>/dev/null; then
        if cp -p "$SVC_WORK/definition" "$SVC_DEF.restore.$$" && mv -f "$SVC_DEF.restore.$$" "$SVC_DEF"; then
            success "Restored the saved service definition at ${SVC_DEF}"
            if [ "$SVC_KIND" = "systemd" ] && ! systemctl --user daemon-reload >/dev/null 2>&1; then
                warn "Could not reload the systemd user manager."
                _ok=0
            fi
        else
            rm -f "$SVC_DEF.restore.$$"
            warn "Could not restore ${SVC_DEF}."
            _ok=0
        fi
    fi
    if [ "$_ok" = "1" ] && [ "$SVC_ENABLED" = "1" ]; then
        if ! service_env_usable "$SVC_INTERP"; then
            warn "Not restarting the Conductor service: its environment (${SVC_INTERP}) is missing or cannot import its startup dependencies, and enabling it would start a restart loop."
            _ok=0
        else
            case "$SVC_KIND" in
                launchd)
                    if launchctl enable "$(service_launchd_target)" >/dev/null 2>&1; then
                        _loaded=$(service_launchd_loaded) || _loaded="unknown"
                        if [ "$_loaded" != "1" ] \
                            && ! launchctl bootstrap "$(service_launchd_domain)" "$SVC_DEF" >/dev/null 2>&1; then
                            _ok=0
                        fi
                    else
                        _ok=0
                    fi
                    ;;
                systemd)
                    systemctl --user enable --now "$SERVICE_UNIT" >/dev/null 2>&1 || _ok=0
                    ;;
            esac
            if [ "$_ok" = "1" ]; then
                success "Re-enabled and restarted the Conductor service (${SVC_INTERP})"
            else
                warn "Could not re-enable the Conductor service."
                if ! service_disable_and_stop; then
                    _shutdown=0
                    warn "Compensating shutdown failed; persistent enablement or running state is unresolved."
                fi
            fi
        fi
    elif [ "$_ok" = "1" ]; then
        info "The Conductor service was stopped before the upgrade and remains disabled."
    fi
    if [ "$_ok" = "1" ]; then
        rm -rf "$SVC_WORK"
        SVC_WORK=""
        return 0
    fi
    if [ "$_shutdown" = "1" ]; then
        warn "Service recovery could not complete; the Conductor service is left disabled."
    else
        warn "Service recovery could not complete; the Conductor service's enabled/running state is unresolved."
    fi
    if [ -n "$SVC_WORK" ]; then
        warn "Recovery artifacts were kept in ${SVC_WORK} (definition, registration.txt)."
    fi
    printf '  Once Conductor runs again (re-run this installer if needed), restore it with:\n\n' >&2
    if [ "$SVC_ENABLED" = "1" ]; then
        printf '      CONDUCTOR_HOME=%s conductor service install\n\n' "$(sh_quote "$SVC_HOME")" >&2
    else
        printf '      CONDUCTOR_HOME=%s conductor service install --no-start\n\n' "$(sh_quote "$SVC_HOME")" >&2
    fi
    return 1
}

# The one exit path: recover the service if this run stopped it and did not
# finish, then remove the temp dir. Idempotent across EXIT and the signal
# traps. A trap only runs once the shell's foreground child has exited, so
# recovery never races a still-running `uv tool install`.
installer_cleanup() {
    [ "$CLEANUP_RAN" = "1" ] && return 0
    CLEANUP_RAN=1
    set +e
    service_recover
    if [ -n "$tmpdir" ]; then
        rm -rf "$tmpdir"
    fi
    return 0
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

main() {
    printf '\n\033[1mConductor Installer\033[0m\n\n'

    if [ -n "$RELEASE" ] && [ -n "$SOURCE" ]; then
        error "--release and --source cannot be combined."
    fi

    # --- uv ---
    if ! need_cmd uv; then
        info "uv not found — installing…"
        curl -sSfL https://astral.sh/uv/install.sh | sh
        if [ -f "$HOME/.local/bin/env" ]; then
            . "$HOME/.local/bin/env"
        fi
        export PATH="$HOME/.local/bin:$PATH"
        if ! need_cmd uv; then
            error "uv installation succeeded but 'uv' is not on PATH. Please add ~/.local/bin to your PATH and retry."
        fi
        success "uv installed"
    else
        success "uv found at $(command -v uv)"
    fi

    # --- Determine install source ---
    install_source=""
    display_version=""
    skip_constraints=0
    tag_name=""
    install_apple=0

    if [ -n "$SOURCE" ]; then
        install_source="$SOURCE"
        display_version="(local source)"
        skip_constraints=1
        info "Using local source override: $SOURCE"
    else
        tag_name="$RELEASE"
        if [ -z "$tag_name" ]; then
            info "Fetching latest release…"
            release_json=$(download_stdout "$GITHUB_API")
            tag_name=$(printf '%s' "$release_json" | grep -o '"tag_name"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | cut -d'"' -f4)
            if [ -z "$tag_name" ]; then
                error "Could not determine latest release tag from GitHub API."
            fi
            success "Latest release: ${tag_name}"
        fi
        if apple_eligible; then install_apple=1; fi
        if [ -n "$RELEASE" ] || [ "$install_apple" = 1 ]; then
            case "$tag_name" in *[!a-z0-9.-]*) error "Invalid release tag." ;; esac
            printf '%s\n' "$tag_name" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+(-(alpha|beta|rc)\.[0-9]+|(a|b|rc)[0-9]+)?$' \
                || error "Expected a release tag such as v0.2.0 or v0.2.0-beta.1."
        fi
        if [ "$install_apple" = 1 ]; then
            # Hatch normalizes prerelease tags to PEP 440 wheel versions.
            wheel_version=$(printf '%s' "${tag_name#v}" | sed 's/-alpha\./a/;s/-beta\./b/;s/-rc\./rc/')
            install_source="${GITHUB_DL}/${tag_name}/conductor_cli-${wheel_version}-py3-none-any.whl"
        else
            install_source="git+https://github.com/${REPO}.git@${tag_name}"
        fi
        display_version="$tag_name"
    fi

    # --- Extras: carry the existing install's extras forward, plus any requested ---
    #
    # `receipt_now` is what is installed; `existing_extras` is what we choose
    # to carry. They differ under --no-preserve-extras, and the up-to-date
    # check below has to compare against the former -- comparing against the
    # latter made the opt-out a no-op, since the flag zeroes it and both sides
    # then match.
    validate_extras "$EXTRAS"
    receipt_readable=1
    raw_extras=$(receipt_extras) || receipt_readable=0
    receipt_now=$(merge_extras "$raw_extras" "")
    if [ "$receipt_readable" = "0" ]; then
        # Warn and keep going rather than aborting: a broken receipt is
        # exactly the state a reinstall is meant to repair, so refusing would
        # take away the remedy. But say plainly that extras cannot be carried,
        # because the alternative -- proceeding silently -- is how [tui]/[aca]
        # disappear without anyone noticing.
        warn "Could not read the existing install's uv receipt; extras cannot be preserved."
        warn "Re-run with --extras <a,b> to reinstate any you had."
    fi
    existing_extras=""
    [ "$NO_PRESERVE_EXTRAS" = "1" ] || existing_extras="$receipt_now"
    resolved_extras=$(merge_extras "$existing_extras" "$EXTRAS")
    if [ -n "$resolved_extras" ]; then
        info "Including extras: ${resolved_extras}"
        install_source=$(apply_extras "$install_source" "$resolved_extras")
    elif [ -n "$receipt_now" ]; then
        info "Dropping extras: ${receipt_now}"
    fi

    # --- Existing-install check (only for the GitHub-release path) ---
    if [ -z "$SOURCE" ] && need_cmd conductor; then
        current_version=$(conductor --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[^ ]*' | head -1 || true)
        if [ -n "$current_version" ]; then
            latest_version=$(printf '%s' "$tag_name" | sed 's/^v//')
            # An already-current version is only a no-op when the extras on
            # disk already match what this run would install: `--extras tui`
            # (or --no-preserve-extras) still has work to do, and reporting
            # "up to date" would silently skip it.
            if [ -z "$RELEASE" ] && [ "$current_version" = "$latest_version" ] \
                && [ "$resolved_extras" = "$receipt_now" ] \
                && [ "$receipt_readable" = "1" ]; then
                success "Conductor v${current_version} is already installed and up to date."
                if [ "$install_apple" = 1 ]; then
                    info "To repair the Apple helper, rerun install.sh --release ${tag_name}."
                fi
                printf '\n  Run \033[1mconductor --help\033[0m to get started.\n\n'
                return 0
            fi
            info "Upgrading Conductor: v${current_version} → ${tag_name}"
        fi
    fi

    # --- Working temp dir + the single cleanup/recovery path ---
    # Created before supervision is stopped so the recovery path always has
    # somewhere to work. The EXIT trap re-exits with the original status, so
    # a failure is never masked by recovery's own outcome.
    tmpdir=$(mktemp -d)
    trap '_installer_status=$?; installer_cleanup; exit "$_installer_status"' EXIT
    trap 'installer_cleanup; exit 129' HUP
    trap 'installer_cleanup; exit 130' INT
    trap 'installer_cleanup; exit 143' TERM

    # --- conductor service: inspect, then stop supervision (even under --force) ---
    service_preflight
    service_stop_for_upgrade

    # --- Safety: detect other running conductor processes ---
    if [ "$FORCE_FLAG" != "1" ]; then
        running=$(find_running_conductor || true)
        if [ -n "$running" ]; then
            warn "Other Conductor processes are running:"
            printf '%s\n' "$running" | while IFS= read -r line; do
                printf '    • %s\n' "$line"
            done
            printf '\n  These can hold file locks that may cause the upgrade to fail.\n'
            printf "  Stop them ('conductor stop --all' for background dashboards),\n"
            printf "  re-run with --auto-stop to stop them automatically,\n"
            printf "  or re-run with --force to skip this check entirely.\n\n"

            should_stop=0
            if [ "$AUTO_STOP" = "1" ]; then
                should_stop=1
            elif [ ! -t 0 ] || [ ! -r /dev/tty ]; then
                # No TTY (curl | sh from a script, CI pipe, etc.) — refuse to guess.
                error "Aborted (other Conductor processes running; re-run with --auto-stop to stop them, or --force to skip the check)."
            else
                printf '  Stop them now and continue? [y/N] '
                read -r ans </dev/tty || ans=''
                case "$ans" in
                    y|Y|yes|YES) should_stop=1 ;;
                    *) error "Aborted." ;;
                esac
            fi

            if [ "$should_stop" = "1" ]; then
                stop_running_conductor "$running"
            fi
        fi
    fi

    constraints_file=""

    # --- Constraints (skipped for local-source overrides) ---
    if [ "$skip_constraints" -eq 0 ] && [ -n "$tag_name" ]; then
        info "Downloading constraints…"
        download "${GITHUB_DL}/${tag_name}/constraints.txt" "${tmpdir}/constraints.txt" 2>/dev/null \
            && download "${GITHUB_DL}/${tag_name}/constraints.txt.sha256" "${tmpdir}/constraints.txt.sha256" 2>/dev/null \
            && {
                info "Verifying checksum…"
                expected_hash=$(cut -d' ' -f1 "${tmpdir}/constraints.txt.sha256")
                verify_checksum "${tmpdir}/constraints.txt" "$expected_hash"
                success "Checksum verified"
                constraints_file="${tmpdir}/constraints.txt"
            } || {
                warn "Could not download/verify constraints; installing without."
                constraints_file=""
            }
    fi

    # --- Install with retries ---
    info "Installing Conductor ${display_version}…"
    report_index_override
    log_file="${tmpdir}/uv-install.log"
    if ! uv_install_with_retry "$install_source" "$constraints_file" "$log_file"; then
        printf '\n  ── uv tool install output ──\n' >&2
        if [ -s "$log_file" ]; then
            sed 's/^/  /' "$log_file" >&2
        else
            printf '  (no output captured)\n' >&2
        fi
        printf '\n' >&2
        case "${INSTALL_FAILURE_KIND:-other}" in
            network)
                print_index_guidance
                error "uv tool install failed: could not reach the package index"
                ;;
            git)
                print_git_host_guidance
                error "uv tool install failed: could not reach github.com"
                ;;
            *)
                error "uv tool install failed after retries"
                ;;
        esac
    fi
    # uv reports an extra it does not recognise as a warning and still exits
    # 0, and the log is only shown on failure -- so without this the run ends
    # in a green checkmark having installed nothing the user asked for.
    if grep -q 'does not have an extra named' "$log_file" 2>/dev/null; then
        grep 'does not have an extra named' "$log_file" | while IFS= read -r line; do
            warn "$line"
        done
    fi
    success "Conductor ${display_version} installed"

    # --- Update shell PATH ---
    if [ "$SKIP_PATH_UPDATE" = "1" ]; then
        info "Skipping shell PATH update (CONDUCTOR_INSTALL_SKIP_PATH_UPDATE=1)."
    else
        info "Ensuring conductor is on PATH for new shells…"
        if uv tool update-shell >/dev/null 2>&1; then
            success "PATH updated (restart your shell to pick up the change)"
        else
            warn "Could not update shell PATH automatically. Run 'uv tool update-shell' manually."
        fi
    fi

    # --- Verify ---
    verified_version=$(verify_install || true)
    if [ -n "$verified_version" ]; then
        success "Verified: conductor v${verified_version} responds correctly"
    else
        warn "Could not run conductor --version after install (PATH may need a fresh shell)."
    fi

    if [ "$install_apple" = 1 ]; then
        info "Installing the Apple helper for ${tag_name}…"
        if install_apple_helper; then
            success "Verified and installed the Apple helper"
        else
            warn "Could not install the Apple helper for ${tag_name}. The base CLI remains usable."
            warn "To repair the Apple provider, rerun install.sh --release ${tag_name}."
        fi
    fi

    # --- conductor service: re-register through the new environment ---
    service_finalize

    printf '\n  Run \033[1mconductor --help\033[0m to get started.\n'
    printf '  Run \033[1mconductor update\033[0m to check for future updates.\n\n'
}

main
