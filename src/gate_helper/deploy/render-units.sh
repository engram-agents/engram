#!/usr/bin/env bash
# Render the two gate-helper units from their templates. Prints them on standard output,
# or writes them into --out DIR. Writes nothing anywhere else, and never reads the token
# file (it only puts its PATH into the unit).
#
#   render-units.sh --engine-account NAME --engine-uid N --helper-account NAME \
#       --gate-sha256 HEX64 --login-map /abs/path --pool-marker TEXT --token-file /abs/path \
#       [--login-map-admin-uid N]... [--out DIR]
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
die() { echo "render-units.sh: $*" >&2; exit 2; }

engine_account="" engine_uid="" helper_account="" sha="" login_map="" marker="" token_file="" out=""
admin_uids=()
while [ $# -gt 0 ]; do
    [ $# -ge 2 ] || die "missing value for $1"
    case "$1" in
        --engine-account) engine_account="$2" ;;
        --engine-uid) engine_uid="$2" ;;
        --helper-account) helper_account="$2" ;;
        --gate-sha256) sha="$2" ;;
        --login-map) login_map="$2" ;;
        --login-map-admin-uid) admin_uids+=("$2") ;;
        --pool-marker) marker="$2" ;;
        --token-file) token_file="$2" ;;
        --out) out="$2" ;;
        *) die "unknown argument: $1" ;;
    esac
    shift 2
done

account_re='^[a-z_][a-z0-9_-]{0,31}$'
uid_re='^[1-9][0-9]{0,9}$'
path_re='^/[A-Za-z0-9/._-]+$'
[[ "$engine_account" =~ $account_re ]] || die "--engine-account must be a plain account name"
[[ "$helper_account" =~ $account_re ]] || die "--helper-account must be a plain account name"
[ "$helper_account" != "root" ] || die "--helper-account must not be root"
[[ "$engine_uid" =~ $uid_re ]] || die "--engine-uid must be a number above 0 (root is never the engine)"
[[ "$sha" =~ ^[0-9a-f]{64}$ ]] || die "--gate-sha256 must be 64 lower-case hex characters"
[[ "$login_map" =~ $path_re ]] || die "--login-map must be an absolute path (letters, digits, / . _ -)"
[[ "$token_file" =~ $path_re ]] || die "--token-file must be an absolute path (letters, digits, / . _ -)"
for u in ${admin_uids[@]+"${admin_uids[@]}"}; do
    [[ "$u" =~ ^[0-9]{1,10}$ ]] || die "--login-map-admin-uid must be a number"
done
# The marker must be a text no agent can be named (the helper refuses it at run time too).
[ -n "$marker" ] || die "--pool-marker is required"
[[ "$marker" =~ ^[a-z0-9:._-]+$ ]] || die "--pool-marker may hold lower-case letters, digits and : . _ - only"
[[ "$marker" =~ ^[a-z0-9][a-z0-9_-]{0,63}$ ]] && die "--pool-marker could be an agent's name"

admin_args=""
for u in ${admin_uids[@]+"${admin_uids[@]}"}; do
    admin_args+=" \\"$'\n'"    --login-map-admin-uid ${u}"
done

render() {
    local text
    text="$(cat "$1")"
    text="${text//\{\{ENGINE_ACCOUNT\}\}/$engine_account}"
    text="${text//\{\{ENGINE_UID\}\}/$engine_uid}"
    text="${text//\{\{HELPER_ACCOUNT\}\}/$helper_account}"
    text="${text//\{\{GATE_SHA256\}\}/$sha}"
    text="${text//\{\{LOGIN_MAP\}\}/$login_map}"
    text="${text//\{\{POOL_MARKER\}\}/$marker}"
    text="${text//\{\{TOKEN_FILE\}\}/$token_file}"
    text="${text//\{\{LOGIN_MAP_ADMIN_ARGS\}\}/$admin_args}"
    printf '%s\n' "$text"
}

socket_unit="engram-gate-helper.socket"
service_unit="engram-gate-helper@.service"
socket_text="$(render "$here/engram-gate-helper.socket.template")"
service_text="$(render "$here/engram-gate-helper@.service.template")"
case "$socket_text$service_text" in
    *"{{"*) die "an unfilled placeholder is left in a template" ;;
esac

if [ -n "$out" ]; then
    mkdir -p -- "$out"
    printf '%s\n' "$socket_text" > "$out/$socket_unit"
    printf '%s\n' "$service_text" > "$out/$service_unit"
else
    printf '# ---- %s\n%s\n# ---- %s\n%s\n' "$socket_unit" "$socket_text" "$service_unit" "$service_text"
fi
