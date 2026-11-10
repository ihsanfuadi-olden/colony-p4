#!/bin/bash

# Default values
SKIP_ROUTER=false
VIDEOS_DIR=""
AUTO_MOUNT_DEVICE=""
AUTO_MOUNT_POINT=""
AUTO_MOUNT_FSTYPE=""
AUTO_MOUNT_OPTS=""
# Default path
INSTALL_PATH="/opt/server"

# Check if the script is running with sudo
if [ -z "$SUDO_USER" ]; then
    echo "This script must be run with sudo."
    echo "usage:"
    echo -e "\tsudo $0"
    exit 1
fi

# Check arguments
while [[ "$#" -gt 0 ]]; do
    case $1 in
        --no-router) SKIP_ROUTER=true ;;
        --videos-path) VIDEOS_DIR="$2"; shift ;;
        --path) INSTALL_PATH="$2"; shift ;;
        *) echo "Unknown parameter passed: $1"; exit 1 ;;
    esac
    shift
done

# CONSTANT
OLD_APP_PATH=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
APP_PATH=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HOME_USER=$(sudo -u "$SUDO_USER" bash -c 'echo $HOME')

firewall_allow() {
    local proto=$1 port=$2 source=$3 comment=$4
    if ufw status 2>/dev/null | grep -q active; then
        if [ "$source" = "any" ]; then
            ufw allow "$port/$proto" comment "$comment"
        else
            ufw allow from "$source" to any port "$port" proto "$proto" comment "$comment"
        fi
    elif command -v iptables &>/dev/null; then
        if [ "$source" = "any" ]; then
            if ! iptables -C INPUT -p "$proto" --dport "$port" -j ACCEPT 2>/dev/null; then
                iptables -A INPUT -p "$proto" --dport "$port" -j ACCEPT
            fi
        else
            if ! iptables -C INPUT -s "$source" -p "$proto" --dport "$port" -j ACCEPT 2>/dev/null; then
                iptables -A INPUT -s "$source" -p "$proto" --dport "$port" -j ACCEPT
            fi
        fi
    fi
}

server_relocate_files() {
    if [ "$APP_PATH" != "$INSTALL_PATH" ]; then
        echo "=== Installing ==="
        mkdir -p "$INSTALL_PATH" || exit 1

        cp -r "$APP_PATH/." "$INSTALL_PATH/" || exit 1

        APP_PATH="$INSTALL_PATH"

        cd "$APP_PATH" || exit
    fi

    chown -R "$SUDO_USER":"$SUDO_USER" "$APP_PATH" || exit 1
}

server_install_deps() {
    echo "=== Installing Dependencies ==="
    apt update -qq > /dev/null 2>&1 || { echo "  Error: apt update failed."; exit 1; }
    apt install -y -qq avahi-daemon avahi-utils vlc ffmpeg gstreamer1.0-libav python3-venv sshpass chrony jq openssh-server curl > /dev/null 2>&1 || { echo "  Error: dependency installation failed."; exit 1; }
}

server_setup_router() {
    echo "=== Setup The Server As Router ==="
    ./scripts/setup_dhcp_server.sh || exit 1
    ./scripts/enable_internet_sharing.sh || exit 1
}

server_generate_ssh_key() {
    echo "=== Generating SSH Key ==="
    if [ ! -f "$HOME_USER/.ssh/id_rsa.pub" ]; then
        sudo -u "$SUDO_USER" bash -c "ssh-keygen -q -t rsa -N '' -f $HOME_USER/.ssh/id_rsa"
    else
        echo "Already exist. Skipping."
    fi
}

server_setup_avahi() {
    echo "=== Configuring Avahi Daemon on Server ==="
    sed -i \
      -e 's/^#\?\s*domain-name\s*=.*/domain-name=local/' \
      -e 's/^#\?\s*publish-hinfo\s*=.*/publish-hinfo=yes/' \
      -e 's/^#\?\s*publish-workstation\s*=.*/publish-workstation=yes/' \
      /etc/avahi/avahi-daemon.conf
    systemctl restart avahi-daemon.service > /dev/null 2>&1
}

server_setup_sudoers() {
    # add sudoers to allow restarting the video-concat and video-cleanup services without asking a password
    # used by setup_dome.sh or setup_domes_batch.sh after adding device in constants.py
    echo "=== Configuring Sudoers For Restart Services ==="
    local SUDOERS_FILE="/etc/sudoers.d/99-$SUDO_USER-restart-services"
    local EXPECTED_LINE="$SUDO_USER ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart video-concat.service, /usr/bin/systemctl restart video-cleanup.service"
    if [ ! -f "$SUDOERS_FILE" ] || ! grep -qF "$EXPECTED_LINE" "$SUDOERS_FILE" 2>/dev/null; then
        rm -f "$SUDOERS_FILE"
        echo "$EXPECTED_LINE" | tee "$SUDOERS_FILE" > /dev/null || exit 1
        chmod 0440 "$SUDOERS_FILE"
    fi
}

server_setup_venv() {
    echo "=== Setting up Virtual Environment ==="

    rm -rf "$APP_PATH/.venv"
    sudo -u "$SUDO_USER" python3 -m venv "$APP_PATH/.venv" || exit 1

    local VENV_PIP="$APP_PATH/.venv/bin/pip"

    sudo -u "$SUDO_USER" "$VENV_PIP" install -e . > /dev/null || exit 1
    sudo -u "$SUDO_USER" "$VENV_PIP" install -r requirements.txt > /dev/null || exit 1
}

server_setup_directories() {
    echo "=== Setting up Directories ==="

    local BASE="$VIDEOS_DIR"
    mkdir -p "$BASE/raw" "$BASE/concatenated" "$BASE/used_raw_videos" "$BASE/quarantine" /var/log/pfi-server || exit 1
    chown -R "$SUDO_USER":"$SUDO_USER" "$BASE" /var/log/pfi-server

    if grep -q '^VIDEOS_DIR=' "$APP_PATH/server.conf" 2>/dev/null; then
        sed -i "s|^VIDEOS_DIR=.*|VIDEOS_DIR=\"$VIDEOS_DIR\"|" "$APP_PATH/server.conf"
    else
        echo "VIDEOS_DIR=\"$VIDEOS_DIR\"" >> "$APP_PATH/server.conf"
    fi
    chown "$SUDO_USER":"$SUDO_USER" "$APP_PATH/server.conf"
}

server_setup_services() {
    echo "=== Setting up Services ==="

    local SERVICE_FILE="/etc/systemd/system/video-concat.service"
    cat <<EOF > "$SERVICE_FILE"
[Unit]
Description=Video Concatenation Service
After=network.target

[Service]
User=$SUDO_USER
ExecStart=$APP_PATH/.venv/bin/python3 $APP_PATH/services/video_concat_service.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

    local SERVICE_FILE="/etc/systemd/system/video-cleanup.service"
    cat <<EOF > "$SERVICE_FILE"
[Unit]
Description=Video Cleanup Service
After=network.target

[Service]
User=$SUDO_USER
ExecStart=$APP_PATH/.venv/bin/python3 $APP_PATH/scripts/cleanup_old_videos.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload > /dev/null 2>&1 || exit 1

    systemctl enable video-concat.service > /dev/null 2>&1 || exit 1
    systemctl enable video-cleanup.service > /dev/null 2>&1 || exit 1

    systemctl restart video-concat.service > /dev/null 2>&1 || exit 1
    systemctl restart video-cleanup.service > /dev/null 2>&1 || exit 1
}

server_patch_gui_run_loop() {
    local RUN_LOOP="$APP_PATH/gui_run_loop.sh"
    if grep -q '^INSTALL_PATH=' "$RUN_LOOP"; then
        sed -i 's|^INSTALL_PATH=.*|INSTALL_PATH="'"$APP_PATH"'"|' "$RUN_LOOP"
    else
        sed -i '1a INSTALL_PATH="'"$APP_PATH"'"' "$RUN_LOOP"
    fi
    sed -i 's|python3 /home/$USERNAME/pfizer-server/gui.py|python3 "$INSTALL_PATH/gui.py"|' "$RUN_LOOP"
}

server_setup_app_icon() {
    echo "=== Creating Desktop shortcut ==="

    # Create script to run the gui
    sudo -u "$SUDO_USER" bash -c "cat > '$APP_PATH/scripts/run_gui.sh'" << EOF
#!/bin/bash
pkill -f "python3 gui.py" || true
cd $APP_PATH
source .venv/bin/activate
python3 gui.py
EOF
    chmod +x "$APP_PATH/scripts/run_gui.sh"
    chown "$SUDO_USER":"$SUDO_USER" "$APP_PATH/scripts/run_gui.sh"

    # Create Desktop Entry
    local DESKTOP_FILE="$HOME_USER/Desktop/Olden DOME Video Control.desktop"
    sudo -u "$SUDO_USER" bash -c "cat > '$DESKTOP_FILE'" << EOF
[Desktop Entry]
Type=Application
Name=Olden DOME Video Control
Exec=$APP_PATH/scripts/run_gui.sh
Icon=$APP_PATH/icons/gui_icon.png
Terminal=false
EOF
    chmod +x "$DESKTOP_FILE"
    chown "$SUDO_USER":"$SUDO_USER" "$DESKTOP_FILE"

    # GNOME trust attribute
    DBUS_ADDR="unix:path=/run/user/$(id -u $SUDO_USER)/bus"
    sudo -u "$SUDO_USER" DBUS_SESSION_BUS_ADDRESS="$DBUS_ADDR" \
        gio set "$DESKTOP_FILE" metadata::trusted true || echo "Note: Launching must be manually enabled on desktop."

    # Remove old desktop if exist
    rm -f "$HOME_USER/Desktop/Video Control Panel.desktop"
}

server_setup_ntp() {
    echo "=== Setting up NTP Server ==="

    local NTP_ALLOW="allow 192.168.4.0/24"
    if ! grep -q "^$NTP_ALLOW" /etc/chrony/chrony.conf 2>/dev/null; then
        echo "$NTP_ALLOW" >> /etc/chrony/chrony.conf
    fi

    if ! grep -q "^local stratum" /etc/chrony/chrony.conf 2>/dev/null; then
        echo "local stratum 10" >> /etc/chrony/chrony.conf
    fi

    systemctl restart chrony > /dev/null 2>&1
    systemctl enable chrony > /dev/null 2>&1

    local NTP_LINE="option ntp-servers 192.168.4.1;"
    if [ -f /etc/dhcp/dhcpd.conf ] && ! grep -qF "$NTP_LINE" /etc/dhcp/dhcpd.conf 2>/dev/null; then
        sed -i "/^subnet 192.168.4.0/a\    $NTP_LINE" /etc/dhcp/dhcpd.conf
        systemctl restart isc-dhcp-server 2>/dev/null || true
    fi

}

server_setup_firewall() {
    echo "=== Configuring Firewall Rules ==="
    firewall_allow tcp 22  any "SSH access"
    firewall_allow udp 123 any "NTP for domes"
}

list_and_select_storage() {
    local -a letters=()
    local -a part_devices=()
    local -a part_sizes=()
    local -a part_fstypes=()
    local -a part_mounts=()
    local current_disk=""
    local letter_code=64

    echo "=== Choose Storage To Save DOME Videos ==="
    echo ""
    echo "Available storage:"
    echo ""

    while IFS=' ' read -r name size type fstype mountpoint; do
        [[ "$type" != "disk" && "$type" != "part" ]] && continue
        [[ "$name" == loop* || "$name" == snap* || "$name" == ram* ]] && continue

        if [ "$type" = "disk" ]; then
            current_disk="$name"
            local model
            model=$(lsblk -dn -o MODEL "/dev/$name" 2>/dev/null | head -1)
            model="${model:-Unknown}"
            echo "  Disk: /dev/$name — $model ($size)"
            continue
        fi

        [[ "$name" != "$current_disk"* ]] && continue
        [ -z "$fstype" ] && continue

        ((letter_code++))
        local c
        printf -v c "\\$(printf '%03o' "$letter_code")"

        local mount_display="${mountpoint:- (not mounted)}"

        printf "  %s) %-18s %8s  %-6s %s\n" "$c" "/dev/$name" "$size" "$fstype" "$mount_display"

        letters+=("$c")
        part_devices+=("/dev/$name")
        part_sizes+=("$size")
        part_fstypes+=("$fstype")
        part_mounts+=("$mountpoint")
    done < <(lsblk -ln -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT 2>/dev/null)

    if [ ${#letters[@]} -eq 0 ]; then
        echo "  No usable partitions found!"
        echo "  Use --videos-path <DIR> to specify a directory manually,"
        echo "  or attach a storage device and re-run."
        exit 1
    fi

    local choice=""
    while true; do
        echo ""
        read -p "Select partition [${letters[*]}]: " choice
        choice="${choice^^}"

        if [ -z "$choice" ]; then
            echo "  Please select a partition."
            continue
        fi

        local idx=-1
        for i in "${!letters[@]}"; do
            if [ "${letters[$i]}" = "$choice" ]; then
                idx=$i
                break
            fi
        done

        if [ "$idx" -eq -1 ]; then
            echo "  Invalid selection. Choose from: ${letters[*]}"
            continue
        fi

        break
    done

    local selected_dev="${part_devices[$idx]}"
    local selected_size="${part_sizes[$idx]}"
    local selected_fstype="${part_fstypes[$idx]}"
    local selected_mount="${part_mounts[$idx]}"

    local videos_base=""
    if [ -n "$selected_mount" ]; then
        videos_base="$selected_mount"
        AUTO_MOUNT_DEVICE="$selected_dev"
        AUTO_MOUNT_POINT="$selected_mount"
        AUTO_MOUNT_FSTYPE="$selected_fstype"
        AUTO_MOUNT_OPTS="rw,auto,async,nosuid,nodev,nofail,x-gvfs-show"
        if [ "$selected_fstype" = "vfat" ] || [ "$selected_fstype" = "ntfs" ]; then
            AUTO_MOUNT_OPTS="$AUTO_MOUNT_OPTS,uid=$(id -u "$SUDO_USER"),gid=$(id -g "$SUDO_USER"),dmask=002,fmask=113"
        fi
    else
        local mount_point="/mnt/$(basename "$selected_dev")"
        local mount_opts="rw,auto,async,nosuid,nodev,nofail,x-gvfs-show"
        if [ "$selected_fstype" = "vfat" ] || [ "$selected_fstype" = "ntfs" ]; then
            local uid=$(id -u "$SUDO_USER")
            local gid=$(id -g "$SUDO_USER")
            mount_opts="$mount_opts,uid=$uid,gid=$gid,dmask=002,fmask=113"
        fi
        echo "  Mounting $selected_dev to $mount_point ..."
        mkdir -p "$mount_point"
        if ! mount -o "$mount_opts" "$selected_dev" "$mount_point" 2>/dev/null; then
            echo "  Error: Failed to mount $selected_dev"
            exit 1
        fi
        AUTO_MOUNT_DEVICE="$selected_dev"
        AUTO_MOUNT_POINT="$mount_point"
        AUTO_MOUNT_FSTYPE="$selected_fstype"
        AUTO_MOUNT_OPTS="$mount_opts"
        videos_base="$mount_point"
    fi

    VIDEOS_DIR="${videos_base%/}/dome_videos"

    echo ""
    echo "----------------------------------------"
    echo "      Storage Selection Summary"
    echo "----------------------------------------"
    printf "  Device:       %-22s\n" "$selected_dev"
    printf "  Size:         %-22s\n" "$selected_size"
    printf "  Filesystem:   %-22s\n" "$selected_fstype"
    printf "  Mount Point:  %-22s\n" "$videos_base"
    printf "  Videos Dir:   %-22s\n" "$VIDEOS_DIR"
    echo "----------------------------------------"
    echo ""

    while true; do
        read -p "Proceed with installation? [Y/n]: " confirm
        confirm="${confirm,,}"
        if [ "$confirm" = "n" ] || [ "$confirm" = "no" ]; then
            list_and_select_storage
            return
        fi
        if [ -z "$confirm" ] || [ "$confirm" = "y" ] || [ "$confirm" = "yes" ]; then
            break
        fi
    done
}

setup_server() {
    echo "=== Setting up Server ==="
    server_relocate_files
    server_install_deps
    if [ "$SKIP_ROUTER" = true ]; then
        echo "=== Skipping Router Setup ==="
    else
        server_setup_router
    fi
    server_setup_ntp
    server_setup_firewall
    server_generate_ssh_key
    server_setup_avahi
    server_setup_sudoers
    server_setup_venv
    server_setup_directories
    server_setup_services
    server_patch_gui_run_loop
    server_setup_app_icon

    if dpkg -s iptables-persistent &>/dev/null 2>&1; then
        netfilter-persistent save > /dev/null 2>&1
    fi

    echo "=== Server Setup Complete ==="

    # Remove the old source directory
    if [ "$OLD_APP_PATH" != "$APP_PATH" ]; then
        # Safety check: Don't delete if it's a critical system path or the user's home
        if [[ "$OLD_APP_PATH" != "$HOME_USER" && "$OLD_APP_PATH" != "/" ]]; then
            rm -rf "$OLD_APP_PATH"
        fi
    fi
}

if [ -z "$VIDEOS_DIR" ]; then
    list_and_select_storage
fi
setup_server

if [ -n "$AUTO_MOUNT_DEVICE" ]; then
    uuid=$(blkid -s UUID -o value "$AUTO_MOUNT_DEVICE" 2>/dev/null)
    if ! grep -q "$AUTO_MOUNT_DEVICE" /etc/fstab 2>/dev/null && \
       { [ -z "$uuid" ] || ! grep -q "$uuid" /etc/fstab 2>/dev/null; }; then
        if [ -n "$uuid" ]; then
            echo "UUID=$uuid $AUTO_MOUNT_POINT $AUTO_MOUNT_FSTYPE $AUTO_MOUNT_OPTS 0 2" >> /etc/fstab
            echo "  Added $AUTO_MOUNT_DEVICE to /etc/fstab for persistence."
        fi
    fi
fi

