#!/bin/sh
set -eu

BRIDGE=tcloud-torrent
CHAIN=TCLOUD-TORRENT
TABLE=tcloud_torrent
PRIVATE4="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 127.0.0.0/8"
PRIVATE6="fc00::/7 fe80::/10 ::1/128"

usage() {
    echo "usage: $0 on|off" >&2
    exit 2
}

[ $# -eq 1 ] || usage
[ "$(id -u)" = "0" ] || { echo "run as root (sudo make torrent-firewall)" >&2; exit 1; }
[ "$(uname)" = "Linux" ] || { echo "Linux hosts only: Docker Desktop keeps its networks inside a VM" >&2; exit 1; }

has() {
    command -v "$1" >/dev/null 2>&1
}

xt_off() {
    tool=$1
    while "$tool" -D DOCKER-USER -i "$BRIDGE" -j "$CHAIN" 2>/dev/null; do :; done
    while "$tool" -D INPUT -i "$BRIDGE" -j "$CHAIN-IN" 2>/dev/null; do :; done
    for chain in "$CHAIN" "$CHAIN-IN"; do
        "$tool" -F "$chain" 2>/dev/null || true
        "$tool" -X "$chain" 2>/dev/null || true
    done
}

xt_on() {
    tool=$1
    ranges=$2
    if ! "$tool" -n -L DOCKER-USER >/dev/null 2>&1; then
        echo "$tool: no DOCKER-USER chain, skipped" >&2
        return 1
    fi
    xt_off "$tool"
    "$tool" -N "$CHAIN"
    "$tool" -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
    for range in $ranges; do
        "$tool" -A "$CHAIN" -d "$range" -j DROP
    done
    "$tool" -A "$CHAIN" -j RETURN
    "$tool" -I DOCKER-USER 1 -i "$BRIDGE" -j "$CHAIN"
    "$tool" -N "$CHAIN-IN"
    "$tool" -A "$CHAIN-IN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
    "$tool" -A "$CHAIN-IN" -j DROP
    "$tool" -I INPUT 1 -i "$BRIDGE" -j "$CHAIN-IN"
    echo "$tool: $BRIDGE may reach only the internet"
}

nft_on() {
    nft delete table inet "$TABLE" 2>/dev/null || true
    v4=$(echo "$PRIVATE4" | sed 's/ /, /g')
    v6=$(echo "$PRIVATE6" | sed 's/ /, /g')
    nft -f - <<EOF
table inet $TABLE {
    chain forward {
        type filter hook forward priority filter - 1; policy accept;
        iifname "$BRIDGE" ct state established,related accept
        iifname "$BRIDGE" ip daddr { $v4 } drop
        iifname "$BRIDGE" ip6 daddr { $v6 } drop
    }
    chain input {
        type filter hook input priority filter - 1; policy accept;
        iifname "$BRIDGE" ct state established,related accept
        iifname "$BRIDGE" drop
    }
}
EOF
    echo "nft: $BRIDGE may reach only the internet"
}

uses_iptables() {
    has iptables && iptables -n -L DOCKER-USER >/dev/null 2>&1
}

case "$1" in
    on)
        if ! ip link show "$BRIDGE" >/dev/null 2>&1; then
            echo "warning: interface $BRIDGE not found; start the stack (make up) so the rules have something to match" >&2
        fi
        if uses_iptables; then
            xt_on iptables "$PRIVATE4"
            if has ip6tables; then
                xt_on ip6tables "$PRIVATE6" || true
            fi
        elif has nft; then
            nft_on
        else
            echo "neither iptables with a DOCKER-USER chain nor nft found" >&2
            exit 1
        fi
        ;;
    off)
        if has iptables; then
            xt_off iptables
        fi
        if has ip6tables; then
            xt_off ip6tables
        fi
        if has nft; then
            nft delete table inet "$TABLE" 2>/dev/null || true
        fi
        echo "torrent firewall rules removed"
        ;;
    *)
        usage
        ;;
esac
