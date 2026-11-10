#!/usr/bin/env bash
set -e

main() {
    # -------------------------------
    # INTERFACE AUTO-DETECTION
    # -------------------------------
    # echo "[0] Detecting network interfaces..."

    local WAN_IF LAN_IF LAN_LIST

    is_physical_ethernet() {
        local iface=$1 type
        type=$(cat "/sys/class/net/$iface/type" 2>/dev/null)
        [[ "$type" != "1" ]]                              && return 1
        [[ ! -e "/sys/class/net/$iface/device" ]]         && return 1
        [[ -d "/sys/class/net/$iface/wireless" ]]         && return 1
        [[ -d "/sys/class/net/$iface/phy80211"  ]]        && return 1
        return 0
    }

    WAN_IF=$(ip route show default 2>/dev/null | awk '{print $5}' | head -n1)

    if [ -z "$WAN_IF" ]; then
        echo "  [WARN] No default route found — skipping internet sharing setup."
        return 1
    fi

    pick_lan() {
        local iface
        for iface in /sys/class/net/*/; do
            iface=$(basename "$iface")
            [[ "$iface" == "lo" ]]      && continue
            [[ "$iface" == "$WAN_IF" ]] && continue
            is_physical_ethernet "$iface" || continue
            echo "$iface"
        done
    }

    mapfile -t LAN_LIST < <(pick_lan | sort)

    if [ "${#LAN_LIST[@]}" -eq 0 ]; then
        echo ""
        echo "  [WARN] No suitable LAN interface found — skipping internet sharing setup."
        return 1

    elif [ "${#LAN_LIST[@]}" -eq 1 ]; then
        LAN_IF="${LAN_LIST[0]}"
        # echo "  LAN auto-selected: $LAN_IF"

    else
        local DOWN_LIST
        mapfile -t DOWN_LIST < <(
            for iface in "${LAN_LIST[@]}"; do
                local state
                state=$(cat "/sys/class/net/$iface/operstate" 2>/dev/null)
                [[ "$state" == "down" ]] && echo "$iface"
            done
        )

        if [ "${#DOWN_LIST[@]}" -eq 1 ]; then
            LAN_IF="${DOWN_LIST[0]}"
            # echo "  LAN auto-selected (only disconnected interface): $LAN_IF"
        else
            echo "  Multiple LAN interfaces found:"
            for i in "${!LAN_LIST[@]}"; do
                local state
                state=$(cat "/sys/class/net/${LAN_LIST[$i]}/operstate" 2>/dev/null || echo "unknown")
                printf "    %d) %-20s [%s]\n" "$((i+1))" "${LAN_LIST[$i]}" "$state"
            done
            echo ""
            PS3="  Choose LAN interface number: "
            select iface in "${LAN_LIST[@]}"; do
                [[ -n "$iface" ]] && { LAN_IF="$iface"; break; }
                echo "  Invalid, try again."
            done
        fi
    fi

    if [ "$LAN_IF" = "$WAN_IF" ]; then
        echo "  [WARN] LAN and WAN resolved to the same interface ($LAN_IF) — skipping."
        return 1
    fi

    # echo ""
    # echo "  WAN (internet) : $WAN_IF"
    # echo "  LAN (clients)  : $LAN_IF"

    # -------------------------------
    # IP FORWARDING
    # -------------------------------
    # echo ""
    # echo "[1] Enabling IP forwarding..."
    sudo sysctl -w net.ipv4.ip_forward=1 > /dev/null

    if grep -q '^#*net.ipv4.ip_forward' /etc/sysctl.conf; then
        sudo sed -i 's/^#*net.ipv4.ip_forward.*/net.ipv4.ip_forward=1/' /etc/sysctl.conf
    else
        echo "net.ipv4.ip_forward=1" | sudo tee -a /etc/sysctl.conf > /dev/null
    fi
    # echo "  ip_forward=1 set and persisted."

    # -------------------------------
    # NAT / IPTABLES
    # -------------------------------
    # echo ""
    # echo "[2] Setting up NAT (iptables)..."

    add_rule() {
        local table=$1; shift
        if ! sudo iptables -t "$table" -C "$@" 2>/dev/null; then
            sudo iptables -t "$table" -A "$@"
            # echo "  Added : $*"
        # else
            # echo "  Exists: $*"
        fi
    }

    add_rule nat    POSTROUTING -o "$WAN_IF" -j MASQUERADE
    add_rule filter FORWARD -i "$WAN_IF" -o "$LAN_IF" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
    add_rule filter FORWARD -i "$LAN_IF" -o "$WAN_IF" -j ACCEPT

    # -------------------------------
    # PERSIST IPTABLES RULES
    # -------------------------------
    # echo ""
    # echo "[3] Saving iptables rules..."
    if ! dpkg -s iptables-persistent &>/dev/null; then
        echo "iptables-persistent iptables-persistent/autosave_v4 boolean true"  | sudo debconf-set-selections
        echo "iptables-persistent iptables-persistent/autosave_v6 boolean false" | sudo debconf-set-selections
        sudo DEBIAN_FRONTEND=noninteractive apt-get install -y iptables-persistent -qq > /dev/null 2>&1
    # else
    #     : # already installed
    fi
    sudo netfilter-persistent save > /dev/null 2>&1

    # -------------------------------
    # VERIFICATION
    # -------------------------------
    # echo ""
    # echo "[4] Verification..."
    # echo "  ip_forward : $(cat /proc/sys/net/ipv4/ip_forward)"
    if ! sudo iptables -t nat -L POSTROUTING -n 2>/dev/null | grep -q 'MASQUERADE'; then
        echo "  [WARN] NAT MASQUERADE rule not found."
    fi

    # echo ""
    # echo "  WAN (internet) : $WAN_IF"
    # echo "  LAN (clients)  : $LAN_IF"
    # echo "[✓] Internet sharing enabled: $LAN_IF → $WAN_IF"
}

main "$@"

