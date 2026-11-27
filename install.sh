#!/bin/sh
# SPDX-License-Identifier: MIT
# Asagan Connect: an OpenWrt client installer, not a Headscale server.
set -eu
umask 077

VERSION=0.1.0
PROGRAM=/usr/sbin/asagan-connect
CONFIG=asagan_connect
RULE=asagan_connect_admin
RULE_NAME='Asagan Connect admin'
STATE_DIR=/etc/asagan-connect
SERVER=https://hs.asagan.vip
NODE_NAME=
ADMINS=
ADMIN_OVERRIDE=0
ACTION=install
WORK=
LOCK=
BACKUP=
TRANSACTION=0
DISCONNECT=0
SELF=$0

say() { printf '%s\n' "$*"; }
fail() { say "ERROR: $*" >&2; exit 1; }
get() { uci -q get "$1" 2>/dev/null || :; }
json() { jsonfilter -s "$1" -e "$2" 2>/dev/null || :; }

help_text() {
    cat <<'EOF'
Asagan Connect — remote OpenWrt management over Headscale

  sh install.sh --name router-03
  asagan-connect status
  asagan-connect doctor
  asagan-connect access --admin-ip 100.64.0.1 --admin-ip 100.64.0.4
  asagan-connect uninstall [--disconnect]

Options:
  --server URL       HTTPS Headscale URL (default: https://hs.asagan.vip)
  --name NAME        Unique router name: lowercase letters, digits, hyphens
  --admin-ip IP      Allowed admin VPN IPv4; repeat to replace the entire list
                     First-install defaults: 100.64.0.1 and 100.64.0.4
  --version          Print version

The agent opens TCP 22/80/443 on tailscale0 for the selected admins.
Headscale must also authorize those admins in its access policy.
No root passwords, auth keys, exit nodes, LAN routes or API 9090 are configured.
EOF
}

load_config() {
    command -v uci >/dev/null 2>&1 || return 0
    value=$(get "$CONFIG.main.server")
    [ -z "$value" ] || SERVER=$value
    NODE_NAME=$(get "$CONFIG.main.hostname")
    ADMINS=$(get "$CONFIG.main.admin_ip")
}

valid_admin() {
    printf '%s\n' "$1" | awk -F. '
        NF != 4 { exit 1 }
        { for (i=1; i<=4; i++) {
            if ($i !~ /^[0-9]+$/ || length($i)>3 || $i+0>255) exit 1
            if (length($i)>1 && substr($i,1,1)=="0") exit 1
        }}
        $1 != 100 || $2+0 < 64 || $2+0 > 127 { exit 1 }
    '
}

validate() {
    printf '%s\n' "$SERVER" | grep -Eq '^https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?$' ||
        fail 'Use an HTTPS server URL without a path, password or query string.'
    hostport=${SERVER#https://}
    case "$hostport" in
        *:*) port=${hostport##*:}; [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || fail 'Invalid HTTPS port.' ;;
    esac
    if [ -n "$NODE_NAME" ]; then
        [ "${#NODE_NAME}" -le 63 ] || fail 'Router name must be at most 63 characters.'
        printf '%s\n' "$NODE_NAME" | grep -Eq '^[a-z0-9]([a-z0-9-]*[a-z0-9])?$' || fail 'Invalid router name.'
    fi
    if [ -z "$ADMINS" ]; then ADMINS='100.64.0.1 100.64.0.4'; fi
    unique=
    for ip in $ADMINS; do
        valid_admin "$ip" || fail "Invalid admin VPN IPv4: $ip"
        case " $unique " in *" $ip "*) ;; *) unique="${unique:+$unique }$ip" ;; esac
    done
    ADMINS=$unique
}

cleanup() {
    result=$?
    trap - EXIT HUP INT TERM
    if [ "$TRANSACTION" = 1 ] && [ -n "$BACKUP" ]; then
        say 'Installation failed. Restoring previous firewall and agent files.' >&2
        uci -q revert "firewall.$RULE" >/dev/null 2>&1 || :
        uci -q revert "$CONFIG" >/dev/null 2>&1 || :
        cp -p "$BACKUP/firewall" /etc/config/firewall || :
        if [ -f "$BACKUP/config" ]; then
            cp -p "$BACKUP/config" "/etc/config/$CONFIG" || :
        else
            rm -f "/etc/config/$CONFIG"
        fi
        if [ -f "$BACKUP/agent" ]; then
            cp -p "$BACKUP/agent" "$PROGRAM" || :
        else
            rm -f "$PROGRAM"
        fi
        /etc/init.d/firewall reload >/dev/null 2>&1 || :
        say "Backup: $BACKUP" >&2
    fi
    if [ -n "$WORK" ]; then rm -f "$WORK/agent" "$WORK/up.log"; rmdir "$WORK" 2>/dev/null || :; fi
    if [ -n "$LOCK" ]; then rmdir "$LOCK" 2>/dev/null || :; fi
    exit "$result"
}

prepare() {
    [ "$(id -u)" = 0 ] || fail 'Run as root on the target OpenWrt router.'
    [ -f /etc/openwrt_release ] || fail 'This installer requires OpenWrt.'
    command -v uci >/dev/null 2>&1 || fail 'uci is missing.'
    command -v fw4 >/dev/null 2>&1 || fail 'OpenWrt firewall4 is required.'
    command -v jsonfilter >/dev/null 2>&1 || fail 'jsonfilter is missing.'
    if [ -f /etc/headscale/config.yaml ]; then
        fail 'This device hosts Headscale. Install this client on a remote router instead.'
    fi
    [ -z "$(uci -q changes firewall)" ] || fail 'Save or discard pending firewall changes first.'
    [ -z "$(uci -q changes "$CONFIG")" ] || fail 'Save or discard pending agent changes first.'
    if uci -q get "firewall.$RULE" >/dev/null 2>&1; then
        [ "$(get "firewall.$RULE.name")" = "$RULE_NAME" ] || fail 'Firewall section name is already in use.'
    fi
    mkdir -p /var/lock
    if ! mkdir /var/lock/asagan-connect 2>/dev/null; then
        fail 'Another agent command is running. If it crashed, remove /var/lock/asagan-connect first.'
    fi
    LOCK=/var/lock/asagan-connect
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM HUP
    WORK=$(mktemp -d /tmp/asagan-connect.XXXXXX)
}

ensure_tailscale() {
    if ! command -v tailscale >/dev/null 2>&1; then
        say '[1/4] Installing the official OpenWrt Tailscale package...'
        if command -v apk >/dev/null 2>&1; then
            apk update
            apk add tailscale
        elif command -v opkg >/dev/null 2>&1; then
            opkg update
            opkg install tailscale
        else
            fail 'Neither apk nor opkg is available.'
        fi
    else
        say '[1/4] Tailscale is already installed.'
    fi
    /etc/init.d/tailscale enable
    # Do not restart an already running client or interrupt its connections.
    if ! /etc/init.d/tailscale status >/dev/null 2>&1; then
        /etc/init.d/tailscale start
    fi
    tries=0
    while ! tailscale status --json >"$WORK/up.log" 2>/dev/null; do
        tries=$((tries + 1))
        [ "$tries" -lt 10 ] || fail 'tailscaled is not ready. Check: logread -e tailscaled'
        sleep 1
    done
    snapshot=$(cat "$WORK/up.log")
    prefs=$(tailscale debug prefs 2>/dev/null || :)
    current=$(json "$prefs" '@.ControlURL')
    current=${current%/}
    identity=$(json "$snapshot" '@.Self.ID')
    state=$(json "$snapshot" '@.BackendState')
    have_key=$(json "$snapshot" '@.HaveNodeKey')
    if [ -n "$identity" ] || [ "$state" = Running ] || [ "$have_key" = true ]; then
        [ -n "$current" ] || fail 'Cannot identify the existing Tailscale server. No network switch was made.'
        if [ "$current" != "$SERVER" ]; then
            fail 'Tailscale already has an identity on another server. No network switch was made.'
        fi
    fi
    state_file=$(get 'tailscale.settings.state_file')
    state_file=${state_file:-/etc/tailscale/tailscaled.state}
    case "$state_file" in
        /tmp/*|/var/*|/run/*) fail "Tailscale state is volatile ($state_file). Configure persistent storage first." ;;
    esac
}

begin_transaction() {
    BACKUP="$STATE_DIR/backups/$(date +%Y%m%d-%H%M%S)-$$"
    mkdir -p "$BACKUP"
    chmod 700 "$STATE_DIR" "$STATE_DIR/backups" "$BACKUP"
    cp -p /etc/config/firewall "$BACKUP/firewall"
    if [ -f "/etc/config/$CONFIG" ]; then cp -p "/etc/config/$CONFIG" "$BACKUP/config"; fi
    if [ -f "$PROGRAM" ]; then cp -p "$PROGRAM" "$BACKUP/agent"; fi
    TRANSACTION=1
}

save_agent() {
    [ -f "$SELF" ] || fail 'Download the installer to a file before running it; piping into sh is unsupported.'
    cp "$SELF" "$WORK/agent"
    chmod 755 "$WORK/agent"
    cp "$WORK/agent" "$PROGRAM"
    chmod 755 "$PROGRAM"
    if [ ! -f "/etc/config/$CONFIG" ]; then touch "/etc/config/$CONFIG"; fi
    uci set "$CONFIG.main=agent"
    uci set "$CONFIG.main.version=$VERSION"
    uci set "$CONFIG.main.server=$SERVER"
    uci set "$CONFIG.main.hostname=$NODE_NAME"
    if uci -q get "$CONFIG.main.admin_ip" >/dev/null 2>&1; then uci delete "$CONFIG.main.admin_ip"; fi
    for ip in $ADMINS; do uci add_list "$CONFIG.main.admin_ip=$ip"; done
    uci commit "$CONFIG"
    chmod 600 "/etc/config/$CONFIG"
}

save_access() {
    say '[2/4] Configuring LuCI and SSH access for the admin devices...'
    if uci -q get "firewall.$RULE" >/dev/null 2>&1; then uci delete "firewall.$RULE"; fi
    uci set "firewall.$RULE=rule"
    uci set "firewall.$RULE.name=$RULE_NAME"
    uci set "firewall.$RULE.enabled=1"
    uci set "firewall.$RULE.src=*"
    uci set "firewall.$RULE.device=tailscale0"
    uci set "firewall.$RULE.direction=in"
    for ip in $ADMINS; do uci add_list "firewall.$RULE.src_ip=$ip"; done
    uci set "firewall.$RULE.proto=tcp"
    uci set "firewall.$RULE.dest_port=22 80 443"
    uci set "firewall.$RULE.family=ipv4"
    uci set "firewall.$RULE.target=ACCEPT"
    # No dest_ip: access also works after first registration or a later IP change.
    # Input + tailscale0 + admin IPs does not authorize LAN forwarding or WAN access.
    fw4 check
    uci commit firewall
    /etc/init.d/firewall reload
}

show_pending() {
    say ''
    say 'WAITING FOR ADMIN APPROVAL — installation is saved.'
    say "$auth"
    say 'Send this link to your Headscale administrator. Do not run login again.'
    say 'After approval the saved firewall rule permits access automatically.'
}

connect() {
    snapshot=$(tailscale status --json 2>/dev/null || :)
    auth=$(json "$snapshot" '@.AuthURL')
    case "$auth" in
        "$SERVER"/register/hskey-authreq-*)
            say '[3/4] Reusing the existing authorization request.'
            show_pending
            return 0
            ;;
    esac
    say '[3/4] Connecting to Headscale (up to 15 seconds)...'
    rc=0
    tailscale up "--login-server=$SERVER" "--hostname=$NODE_NAME" \
        --advertise-tags=tag:router --accept-dns=false --accept-routes=false \
        --timeout=15s >"$WORK/up.log" 2>&1 || rc=$?
    snapshot=$(tailscale status --json 2>/dev/null || :)
    state=$(json "$snapshot" '@.BackendState')
    auth=$(json "$snapshot" '@.AuthURL')
    if [ "$state" = Running ] && [ "$rc" -eq 0 ]; then
        return 0
    fi
    if [ -z "$auth" ]; then
        auth=$(grep -oE 'https://[^[:space:]]+/register/hskey-authreq-[A-Za-z0-9_-]+' "$WORK/up.log" | head -n 1 || :)
    fi
    if [ -n "$auth" ]; then
        case "$auth" in
            "$SERVER"/register/hskey-authreq-*) ;;
            *) fail 'The authorization URL does not match the configured Headscale server.' ;;
        esac
        show_pending
        return 0
    fi
    if [ "$rc" -ne 0 ]; then
        # Do not leak raw CLI output, which could contain credentials in future versions.
        fail "Tailscale connection failed (exit $rc, state ${state:-unknown}). Run: asagan-connect doctor"
    fi
    fail "Tailscale did not connect (state ${state:-unknown})."
}

status() {
    say "Asagan Connect $VERSION"
    say "Router: ${NODE_NAME:-not installed}"
    say "Headscale: $SERVER"
    say "Allowed admins: ${ADMINS:-not configured}"
    if ! command -v tailscale >/dev/null 2>&1; then say 'Tailscale: not installed'; return 1; fi
    snapshot=$(tailscale status --json 2>/dev/null || :)
    state=$(json "$snapshot" '@.BackendState')
    say "Tailscale: ${state:-unavailable}"
    ip=$(json "$snapshot" '@.TailscaleIPs[0]')
    if [ -n "$ip" ]; then
        say "LuCI: http://$ip/cgi-bin/luci/"
        say "SSH: ssh root@$ip"
    fi
    if [ "$state" != Running ]; then
        auth=$(json "$snapshot" '@.AuthURL')
        case "$auth" in "$SERVER"/register/hskey-authreq-*) say "Approval: $auth" ;; esac
    fi
    if [ "$(get "firewall.$RULE.name")" = "$RULE_NAME" ]; then
        say 'Managed firewall rule: installed'
    else
        say 'Managed firewall rule: missing'
    fi
}

doctor() {
    status || :
    say ''
    say '--- Local services ---'
    /etc/init.d/tailscale status 2>&1 || :
    /etc/init.d/uhttpd status 2>&1 || :
    /etc/init.d/dropbear status 2>&1 || :
    say '--- VPN interface ---'
    ip -4 address show dev tailscale0 2>&1 || :
    say '--- Managed rule ---'
    uci -q show "firewall.$RULE" 2>&1 || :
    say '--- HTTP/SSH listeners ---'
    netstat -lnt 2>/dev/null | grep -E ':(22|80|443)[[:space:]]' || :
    say '--- Stored Tailscale state path ---'
    value=$(get tailscale.settings.state_file)
    say "${value:-/etc/tailscale/tailscaled.state}"
    say '--- Firewall validation ---'
    fw4 check 2>&1 || :
    say 'A Running VPN or a successful ping does not prove that LuCI/SSH accepts connections.'
    say "Use the printed VPN IP from a connected admin device; sign in with this router's root credentials."
}

uninstall() {
    prepare
    begin_transaction
    if uci -q get "firewall.$RULE" >/dev/null 2>&1; then uci delete "firewall.$RULE"; fi
    fw4 check
    uci commit firewall
    /etc/init.d/firewall reload
    if [ "$DISCONNECT" = 1 ]; then tailscale down; fi
    rm -f "/etc/config/$CONFIG" "$PROGRAM"
    TRANSACTION=0
    say 'Agent and its firewall rule removed. Other firewall rules are unchanged.'
    say "Backup: $BACKUP"
    if [ "$DISCONNECT" = 0 ]; then say 'Tailscale and its registration are retained. Use tailscale down to disconnect.'; fi
}

load_config
case "${1:-}" in
    install|access|status|doctor|uninstall) ACTION=$1; shift ;;
esac
while [ "$#" -gt 0 ]; do
    case "$1" in
        --server|--name|--admin-ip)
            [ "$#" -ge 2 ] || fail "Missing value for $1"
            case "$1" in
                --server) SERVER=${2%/} ;;
                --name) NODE_NAME=$2 ;;
                --admin-ip)
                    if [ "$ADMIN_OVERRIDE" = 0 ]; then ADMINS=; ADMIN_OVERRIDE=1; fi
                    ADMINS="${ADMINS:+$ADMINS }$2"
                    ;;
            esac
            shift 2
            ;;
        --disconnect) DISCONNECT=1; shift ;;
        --version) say "$VERSION"; exit 0 ;;
        --help|-h) help_text; exit 0 ;;
        *) fail "Unknown argument: $1. Run --help." ;;
    esac
done
[ "$DISCONNECT" = 0 ] || [ "$ACTION" = uninstall ] || fail '--disconnect is only valid with uninstall.'
validate
case "$ACTION" in
    status) status ;;
    doctor) doctor ;;
    uninstall) uninstall ;;
    install|access)
        prepare
        if [ "$ACTION" = access ]; then
            [ -f "$PROGRAM" ] && [ -n "$NODE_NAME" ] || fail 'Install Asagan Connect first.'
        fi
        if [ -z "$NODE_NAME" ]; then
            mac=$(cat /sys/class/net/br-lan/address 2>/dev/null || :)
            suffix=$(printf '%s' "$mac" | tr -d ':' | cut -c 7-12)
            [ "${#suffix}" = 6 ] || fail 'Set a unique name with --name router-03.'
            NODE_NAME=router-$suffix
        fi
        ensure_tailscale
        begin_transaction
        save_agent
        save_access
        # Commit the access rule before authorization so no second copy-paste is required.
        TRANSACTION=0
        if [ "$ACTION" = install ]; then connect; fi
        say '[4/4] Configuration saved.'
        say "Backup: $BACKUP"
        status
        ;;
esac
