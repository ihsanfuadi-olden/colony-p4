#!/usr/bin/env bash
set -e

main() {
    # -------------------------------
    # INTERFACE AUTO-DETECTION
    # -------------------------------
    echo "Detecting network interface..."

    local DEFAULT_IFACE IFACE IFACE_LIST USE_NM

    DEFAULT_IFACE=$(ip route show default 2>/dev/null | awk '/default/ {print $5}' | head -n1)

    pick_iface() {
        local iface type
        for iface in /sys/class/net/*/; do
            iface=$(basename "$iface")
            [[ "$iface" == "lo" ]]                     && continue
            [[ "$iface" == "$DEFAULT_IFACE" ]]         && continue
            type=$(cat "/sys/class/net/$iface/type" 2>/dev/null)
            [[ "$type" != "1" ]]                       && continue
            [[ ! -e "/sys/class/net/$iface/device" ]]  && continue
            [[ -d "/sys/class/net/$iface/wireless" ]]  && continue
            [[ -d "/sys/class/net/$iface/phy80211"  ]] && continue
            echo "$iface"
        done
    }

    mapfile -t IFACE_LIST < <(pick_iface | sort)

    if [ "${#IFACE_LIST[@]}" -eq 0 ]; then
        echo ""
        echo "  [WARN] No suitable physical Ethernet interface found."
        return 1

    elif [ "${#IFACE_LIST[@]}" -eq 1 ]; then
        IFACE="${IFACE_LIST[0]}"
        echo "  Auto-selected: $IFACE"

    else
        echo "  Multiple physical interfaces found:"
        for i in "${!IFACE_LIST[@]}"; do
            local state
            state=$(cat "/sys/class/net/${IFACE_LIST[$i]}/operstate" 2>/dev/null || echo "unknown")
            printf "    %d) %-20s [%s]\n" "$((i+1))" "${IFACE_LIST[$i]}" "$state"
        done
        echo ""
        PS3="  Choose interface number: "
        select iface in "${IFACE_LIST[@]}"; do
            [[ -n "$iface" ]] && { IFACE="$iface"; break; }
            echo "  Invalid, try again."
        done
    fi

    # -------------------------------
    # CONFIG DERIVED FROM IFACE
    # -------------------------------
    local IP_ADDR="192.168.4.1/24"
    local SUBNET="192.168.4.0"
    local NETMASK="255.255.255.0"
    local RANGE_START="192.168.4.100"
    local RANGE_END="192.168.4.200"
    local GATEWAY="192.168.4.1"
    local BROADCAST="192.168.4.255"

    local LAN_MAC
    LAN_MAC=$(cat "/sys/class/net/$IFACE/address" 2>/dev/null)

    # echo ""
    # echo "  Interface : $IFACE"
    # echo "  MAC       : $LAN_MAC"
    # echo "  IP        : $IP_ADDR"
    # echo "  Subnet    : $SUBNET/$NETMASK"
    # echo "  DHCP range: $RANGE_START - $RANGE_END"

    # -------------------------------
    # DETECT NETWORK BACKEND
    # -------------------------------
    # echo ""
    # echo "[1] Detecting network backend..."
    USE_NM=false
    if systemctl is-active --quiet NetworkManager; then
        if nmcli device status 2>/dev/null | grep -q "^$IFACE"; then
            USE_NM=true
            # echo "  Backend: NetworkManager (nmcli)"
        fi
    fi
    # [ "$USE_NM" = false ] && echo "  Backend: Netplan"

    # -------------------------------
    # NETWORK CONFIG
    # -------------------------------
    if [ "$USE_NM" = true ]; then
        local CON_NAME
        CON_NAME=$(nmcli -t -f NAME,DEVICE connection show 2>/dev/null \
            | grep ":$IFACE" | head -n1 | cut -d: -f1)

        if [ -z "$CON_NAME" ]; then
            # echo "  Creating new NetworkManager connection..."
            CON_NAME="dhcp-server-$IFACE"
            nmcli connection add type ethernet ifname "$IFACE" con-name "$CON_NAME" > /dev/null 2>&1
        # else
        #     echo "  Updating existing connection: $CON_NAME"
        fi

        nmcli connection modify "$CON_NAME" \
            ipv4.addresses "$IP_ADDR" \
            ipv4.method manual \
            ipv4.gateway "$GATEWAY" \
            ipv4.dns "8.8.8.8 1.1.1.1" \
            ipv6.method ignore \
            ipv4.dad-timeout 0 > /dev/null 2>&1
        if ! nmcli connection up "$CON_NAME" > /dev/null 2>&1; then
            echo "  [WARN] Could not bring up $IFACE — check interface state."
            echo "         Run: sudo nmcli connection up '$CON_NAME'"
        fi

    else
        # echo "  Writing Netplan config..."
        local NETPLAN_FILE="/etc/netplan/01-dhcp-server.yaml"
        sudo tee "$NETPLAN_FILE" > /dev/null <<EOF
network:
  version: 2
  ethernets:
    $IFACE:
      dhcp4: no
      addresses:
        - $IP_ADDR
EOF
        sudo netplan apply > /dev/null 2>&1
    fi

    # -------------------------------
    # DHCP SERVER SETUP
    # -------------------------------
    # echo ""
    # echo "[2] Installing DHCP server..."
    if ! dpkg -s isc-dhcp-server &>/dev/null; then
        sudo apt-get update -qq > /dev/null 2>&1
        sudo apt-get install -y isc-dhcp-server > /dev/null 2>&1
    # else
    #     echo "  isc-dhcp-server already installed, skipping."
    fi

    # echo "[3] Binding DHCP to interface: $IFACE"
    local IFACE_CFG=/etc/default/isc-dhcp-server
    if grep -q '^INTERFACESv4=' "$IFACE_CFG"; then
        sudo sed -i "s/^INTERFACESv4=.*/INTERFACESv4=\"$IFACE\"/" "$IFACE_CFG"
    elif grep -q '^#.*INTERFACESv4=' "$IFACE_CFG"; then
        sudo sed -i "s/^#.*INTERFACESv4=.*/INTERFACESv4=\"$IFACE\"/" "$IFACE_CFG"
    else
        echo "INTERFACESv4=\"$IFACE\"" | sudo tee -a "$IFACE_CFG" > /dev/null
    fi

    # echo "[4] Writing DHCP configuration..."
    sudo tee /etc/dhcp/dhcpd.conf > /dev/null <<EOF
authoritative;

default-lease-time 86400;              # 24 hours
max-lease-time 172800;                 # 48 hours

subnet $SUBNET netmask $NETMASK {
    range $RANGE_START $RANGE_END;
    option routers $GATEWAY;
    option subnet-mask $NETMASK;
    option broadcast-address $BROADCAST;
    option domain-name-servers 8.8.8.8, 1.1.1.1;
    option ntp-servers $GATEWAY;
}
EOF

    # echo "[4.5] Installing cable-swap guard..."
    local SCRIPT_DIR
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

    sudo chmod +x "$SCRIPT_DIR/dhcp-server-guard"
    sudo chmod +x "$SCRIPT_DIR/dhcp-server-watcher"
    sudo chmod +x "$SCRIPT_DIR/check_dhcp_probe.py"

    sudo mkdir -p /etc/systemd/system/isc-dhcp-server.service.d
    sudo tee /etc/systemd/system/isc-dhcp-server.service.d/dhcp-server-guard.conf > /dev/null <<DROPIN
[Service]
ExecStartPre=$SCRIPT_DIR/dhcp-server-guard
DROPIN

    sudo tee /etc/systemd/system/dhcp-server-watcher.service > /dev/null <<WATCHSVC
[Unit]
Description=DHCP Server Watcher
After=isc-dhcp-server.service

[Service]
Type=simple
ExecStart=$SCRIPT_DIR/dhcp-server-watcher
Restart=on-failure
RestartSec=5

[Install]
WantedBy=isc-dhcp-server.service
WATCHSVC

    sudo systemctl daemon-reload > /dev/null 2>&1
    sudo systemctl enable dhcp-server-watcher > /dev/null 2>&1

    # echo "[5] Starting DHCP server..."
    if ! sudo systemctl restart isc-dhcp-server; then
        echo "  [WARN] isc-dhcp-server did not start — another DHCP server detected on $IFACE."
        echo "         Fix cable connections, then run: sudo systemctl restart isc-dhcp-server"
    # else
    #     echo "  DHCP server started."
    fi
    sudo systemctl enable isc-dhcp-server > /dev/null 2>&1

    # Write selected interface to server.conf so the watcher always has current values
    local SERVER_CONF
    SERVER_CONF="$SCRIPT_DIR/../server.conf"
    if grep -q '^LAN_IFACE=' "$SERVER_CONF" 2>/dev/null; then
        sed -i "s|^LAN_IFACE=.*|LAN_IFACE=\"$IFACE\"|" "$SERVER_CONF"
    else
        echo "LAN_IFACE=\"$IFACE\"" >> "$SERVER_CONF"
    fi
    if [ -n "$LAN_MAC" ]; then
        if grep -q '^LAN_MAC=' "$SERVER_CONF" 2>/dev/null; then
            sed -i "s|^LAN_MAC=.*|LAN_MAC=\"$LAN_MAC\"|" "$SERVER_CONF"
        else
            echo "LAN_MAC=\"$LAN_MAC\"" >> "$SERVER_CONF"
        fi
    fi
    sudo systemctl restart dhcp-server-watcher 2>/dev/null || true

    # -------------------------------
    # VERIFICATION
    # -------------------------------
    # echo ""
    # echo "[6] Verification..."
    if ! ip -4 addr show "$IFACE" 2>/dev/null | grep -q '192\.168\.4\.1'; then
        echo "  [WARN] IP 192.168.4.1 not yet visible on $IFACE."
    fi
    if ! systemctl is-active --quiet isc-dhcp-server; then
        echo "  [WARN] isc-dhcp-server is not active."
    fi

    # echo ""
    # echo "  Mode     : $([ "$USE_NM" = true ] && echo 'NetworkManager' || echo 'Netplan')"
    # echo "  Interface: $IFACE"
    # echo "[✓] DHCP server ready on $IFACE ($RANGE_START - $RANGE_END)"
}

main "$@"

