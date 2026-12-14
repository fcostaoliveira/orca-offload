#!/bin/sh
# Public release installer: curl + tar + SHA-256, no compiler or GitHub login.
set -eu
# The whole installer is one function called on the last line, so a download cut
# short while piped to sh defines nothing runnable instead of running a prefix.
# The call is quoted so that a cut inside it is a syntax error too, rather than
# a run that silently lost its options.
main() {
    offload_version=latest
    offload_setup=yes
    offload_agents=yes
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --version) [ "$#" -ge 2 ] || exit 2; offload_version=$2; shift 2 ;;
            --no-setup) offload_setup=no; shift ;;
            --no-agents) offload_agents=no; shift ;;
            --help)
                echo 'Usage: install.sh [--version vX.Y.Z] [--no-setup] [--no-agents]'
                echo '--no-agents: do not add the Orca Offload plugin to Claude Code, Codex and Mistral Vibe.'
                echo 'Exit status 3: files are installed, but nobody could be asked to approve the receiver.'
                exit 0 ;;
            *) echo "Unknown option: $1" >&2; exit 2 ;;
        esac
    done
    case "$offload_version" in *[!a-zA-Z0-9._-]*|'') echo 'Invalid release version' >&2; exit 2 ;; esac
    case "$(uname -s)" in Linux) offload_os=Linux ;; Darwin) offload_os=macOS ;; *) echo 'Supported: Linux and macOS' >&2; exit 1 ;; esac
    case "$(uname -m)" in x86_64) offload_arch=X64 ;; arm64|aarch64) offload_arch=ARM64 ;; *) echo 'Supported: Intel/AMD 64-bit and ARM64' >&2; exit 1 ;; esac
    # Everything is installed under HOME for the account that owns it. `sudo sh`
    # keeps the caller's HOME on macOS and would leave root-owned files there that
    # the helper later refuses to use.
    offload_uid=$(id -u)
    offload_home_uid=$(ls -ldn "${HOME:?HOME is not set}/" | awk 'NR == 1 { print $3 }')
    if [ "$offload_uid" != "$offload_home_uid" ]; then
        if [ "$offload_uid" -eq 0 ]; then
            echo "Run this installer as your own user, without sudo: $HOME does not belong to root." >&2
        else
            echo "HOME ($HOME) belongs to another account." >&2
        fi
        exit 1
    fi
    offload_asset="orca-offload-$offload_os-$offload_arch.tar.gz"
    offload_base=https://github.com/fcostaoliveira/orca-offload/releases
    if [ "$offload_version" = latest ]; then offload_base="$offload_base/latest/download"; else offload_base="$offload_base/download/$offload_version"; fi
    offload_tmp=$(mktemp -d "${TMPDIR:-/tmp}/orca-offload.XXXXXXXX")
    offload_bin_tmp=
    offload_stage=
    trap 'rm -rf "$offload_tmp"; if [ -n "$offload_bin_tmp" ]; then rm -f "$offload_bin_tmp"; fi; if [ -n "$offload_stage" ]; then rm -rf "$offload_stage"; fi' EXIT HUP INT TERM
    for offload_file in REVISION SHA256SUMS "$offload_asset"; do
        curl --proto '=https' --tlsv1.2 -fsSL --retry 2 --connect-timeout 15 --max-time 180 \
            "$offload_base/$offload_file" -o "$offload_tmp/$offload_file"
    done
    offload_revision=$(cat "$offload_tmp/REVISION")
    case "$offload_revision" in *[!a-f0-9]*|'') echo 'Invalid release revision' >&2; exit 1 ;; esac
    [ "${#offload_revision}" -eq 40 ] || { echo 'Invalid release revision length' >&2; exit 1; }
    awk -v asset="$offload_asset" '$2 == asset { print; count++ } END { if (count != 1) exit 1 }' \
        "$offload_tmp/SHA256SUMS" > "$offload_tmp/CHECKSUM"
    if command -v sha256sum >/dev/null 2>&1; then
        (cd "$offload_tmp" && sha256sum -c CHECKSUM)
    elif command -v shasum >/dev/null 2>&1; then
        (cd "$offload_tmp" && shasum -a 256 -c CHECKSUM)
    else
        echo 'Install sha256sum or shasum to verify this download.' >&2; exit 1
    fi
    # Accept only the regular files the release publisher packages.
    printf '%s\n' LICENSE orca-offload receiver/bridge.mjs receiver/orca-plugin.json receiver/pull.mjs receiver/runner.mjs receiver/worker.ts > "$offload_tmp/expected"
    tar -tzf "$offload_tmp/$offload_asset" | LC_ALL=C sort > "$offload_tmp/members"
    cmp -s "$offload_tmp/expected" "$offload_tmp/members" || { echo 'Unexpected release archive contents' >&2; exit 1; }
    tar -tvzf "$offload_tmp/$offload_asset" > "$offload_tmp/types"
    awk 'substr($1,1,1) != "-" { exit 1 }' "$offload_tmp/types" || { echo 'Release contains a non-regular file' >&2; exit 1; }
    mkdir "$offload_tmp/package"
    tar -xzf "$offload_tmp/$offload_asset" -C "$offload_tmp/package"
    chmod 755 "$offload_tmp/package/orca-offload"
    # A helper that cannot start (wrong C library, noexec temporary directory) is a
    # different problem from one that reports another revision.
    offload_status=0
    offload_actual=$("$offload_tmp/package/orca-offload" --revision 2> "$offload_tmp/probe") || offload_status=$?
    if [ "$offload_status" -ne 0 ]; then
        sed -n '1,3p' "$offload_tmp/probe" >&2
        echo "The downloaded helper cannot run on this system ($offload_os-$offload_arch, exit status $offload_status). Nothing was installed." >&2
        if [ "$offload_os" = Linux ]; then
            echo 'Linux releases through v0.5.4 need glibc 2.39 or newer; later releases are static. Install a newer release, or build from source with cargo.' >&2
        fi
        exit 1
    fi
    [ "$offload_actual" = "$offload_revision" ] || { echo 'Downloaded helper revision mismatch' >&2; exit 1; }
    offload_share="$HOME/.local/share/orca-offload"
    offload_release="$offload_share/releases/$offload_revision-$offload_os-$offload_arch"
    mkdir -p "$HOME/.local/bin" "$offload_share/releases"
    [ ! -d "$HOME/.local/bin/orca-offload" ] || { echo 'Helper path is a directory' >&2; exit 1; }
    if [ -e "$offload_share/receiver" ] && [ ! -L "$offload_share/receiver" ]; then
        echo "Refusing to replace an unmanaged directory: $offload_share/receiver" >&2; exit 1
    fi
    if [ -e "$offload_release" ]; then
        while IFS= read -r offload_file; do
            cmp -s "$offload_tmp/package/$offload_file" "$offload_release/$offload_file" || {
                echo "Existing release files differ: $offload_release. Inspect them before reinstalling." >&2; exit 1;
            }
        done < "$offload_tmp/expected"
    else
        # Stage on the same filesystem before making the complete release visible.
        offload_stage=$(mktemp -d "$offload_share/releases/.install.XXXXXXXX")
        cp -R "$offload_tmp/package/." "$offload_stage/"
        mv "$offload_stage" "$offload_release"
        offload_stage=
    fi
    offload_bin_tmp=$(mktemp "$HOME/.local/bin/.orca-offload.XXXXXXXX")
    cp "$offload_release/orca-offload" "$offload_bin_tmp"
    chmod 755 "$offload_bin_tmp"
    mv -f "$offload_bin_tmp" "$HOME/.local/bin/orca-offload"
    offload_bin_tmp=
    ln -sfn "$offload_release/receiver" "$offload_share/receiver"
    echo "Installed Orca Offload $offload_revision ($offload_os-$offload_arch)."
    echo "Receiver: $offload_share/receiver"
    # The skill and session hook for the agent CLIs found here. Never fatal: the
    # helper works without them, and the command can be rerun on its own.
    if [ "$offload_agents" = yes ]; then
        "$HOME/.local/bin/orca-offload" agents install || echo 'The agent plugins were not fully set up; see above. Rerun `orca-offload agents install` once resolved.' >&2
    fi
    [ "$offload_setup" = yes ] || exit 0

    # Use Orca's own executable, never the Linux screen reader named /usr/bin/orca.
    if [ -n "${ORCA_CLI_COMMAND:-}" ]; then offload_orca=$ORCA_CLI_COMMAND
    elif [ -n "${ORCA_DEV_REPO_ROOT:-}" ]; then offload_orca=orca-dev
    elif [ "$offload_os" = Linux ] && [ -x "$HOME/.config/orca/linux-orca-cli-shim/orca" ]; then offload_orca="$HOME/.config/orca/linux-orca-cli-shim/orca"
    elif [ "$offload_os" = Linux ]; then offload_orca=orca-ide
    else offload_orca=orca
    fi
    # Resolve once in this trusted installation shell, then pass the same absolute
    # CLI to the profile builder. Quick Commands never repeat this PATH lookup.
    case "$offload_orca" in
        /*) ;;
        *) offload_orca=$(command -v "$offload_orca") || { echo 'Open an Orca terminal and rerun setup.' >&2; exit 1; } ;;
    esac
    case "$offload_orca" in /*) ;; *) echo 'ORCA_CLI_COMMAND must name an absolute executable.' >&2; exit 1 ;; esac
    [ -f "$offload_orca" ] && [ -x "$offload_orca" ] || { echo 'The selected Orca CLI is unavailable.' >&2; exit 1; }
    export ORCA_CLI_COMMAND="$offload_orca"
    if "$offload_orca" plugin dev load "$offload_share/receiver" --json > "$offload_tmp/load.json" 2>&1; then
        :
    else
        awk '{ gsub(/ap1-[a-zA-Z0-9_-]+/, "[approval fingerprint]"); print }' "$offload_tmp/load.json"
        offload_approval=$(awk '{ while (match($0,/ap1-[a-zA-Z0-9_-]+/)) { print substr($0,RSTART,RLENGTH); $0=substr($0,RSTART+RLENGTH) } }' "$offload_tmp/load.json" | sort -u)
        [ -n "$offload_approval" ] && [ "$(printf '%s\n' "$offload_approval" | wc -l | tr -d ' ')" -eq 1 ] || {
            echo 'Files installed, but Orca could not load the receiver. Run this installer from an Orca terminal after resolving the error above.' >&2; exit 1;
        }
        echo 'The Offload receiver runs code with your account’s access to this computer.'
        if ( : < /dev/tty ) 2>/dev/null; then
            printf 'Approve and enable this receiver? [y/N] ' > /dev/tty
            IFS= read -r offload_answer < /dev/tty || offload_answer=no
        else
            # Nobody declined: automation must not read this as a finished setup.
            echo 'Files installed, but the receiver is NOT enabled: there is no terminal to ask for approval. Rerun this installer from an interactive terminal, or pass --no-setup to install files only.' >&2
            exit 3
        fi
        case "$offload_answer" in
            y|Y|yes|YES) "$offload_orca" plugin dev load "$offload_share/receiver" --approve "$offload_approval" --json ;;
            *) echo 'Files installed; receiver is not enabled. Rerun and approve when ready.'; exit 0 ;;
        esac
    fi
    if ! "$HOME/.local/bin/orca-offload" mobile-actions --install; then
        "$HOME/.local/bin/orca-offload" mobile-actions
    fi
    echo 'Ready for pairing. No transfer was started.'
}
eval 'main "$@"'
