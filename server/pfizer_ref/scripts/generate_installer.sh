#!/bin/bash
set -e

# ===========================================
# generate_installer.sh
# Generates a self-contained install script with embedded base64 tarball
# Output: dist/install_<8char_git_commit>_<YYYYMMDD>.sh
# ===========================================

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
GIT_COMMIT="$(git -C "$SCRIPT_DIR" rev-parse --short=8 HEAD)"
BUILD_DATE="$(date +%Y%m%d)"
OUTPUT_FILE="$SCRIPT_DIR/dist/install_${BUILD_DATE}_${GIT_COMMIT}.sh"
TEMP_TAR="/tmp/pfizer-server.tar.gz"
TEMP_B64="/tmp/pfizer-server.b64"

mkdir -p "$SCRIPT_DIR/dist"

echo "=== Generating installer ==="
echo "Source:    $SCRIPT_DIR"
echo "Commit:    $GIT_COMMIT"
echo "Date:      $BUILD_DATE"
echo "Output:    $OUTPUT_FILE"

# Step 1: Create tarball
echo "Step 1: Creating tarball..."
tar -czf "$TEMP_TAR" \
  --exclude='.venv' \
  --exclude='__pycache__' \
  --exclude='.git' \
  --exclude='*.pyc' \
  --exclude='*.egg-info' \
  --exclude='.jj' \
  --exclude='dist' \
  --exclude='scripts/generate_installer.sh' \
  --exclude='readme.md' \
  --exclude='.gitignore' \
  -C "$SCRIPT_DIR" .

TAR_HASH="$(sha256sum "$TEMP_TAR" | awk '{print $1}')"
echo "SHA256:    $TAR_HASH"

# Step 2: Encode to base64
echo "Step 2: Encoding to base64..."
base64 -w0 "$TEMP_TAR" >"$TEMP_B64"

# Step 3: Write install.sh template
echo "Step 3: Writing installer template..."

cat >"$OUTPUT_FILE" <<'EOF'
#!/bin/bash

if [ -z "$SUDO_USER" ]; then
    echo "This script must be run with sudo."
    echo "usage:"
    echo -e "\tsudo $0"
    exit 1
fi

# Default values
CLI_ARGS=()

# Check arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --no-router) CLI_ARGS+=("$1") ;;
        --videos-path) CLI_ARGS+=("$1" "$2"); shift ;;
        *) echo "Unknown parameter passed: $1"; exit 1 ;;
    esac
    shift
done

INSTALLER_PATH=$(readlink -f "$0")
INSTALL_DIR="/opt/server"
ORIG_USER="${SUDO_USER:-$USER}"

extract_code() {
    echo "=== Prepare Installations ==="
    mkdir -p "$INSTALL_DIR"

    TEMP_TAR="/tmp/pfizer-server.tar.gz"
    TEMP_DIR="/tmp/pfizer-server-extract"
    SCRIPT_PATH="$(readlink -f "$0")"

    EXPECTED_HASH="<PLACEHOLDER>"

    START_MARKER="__TARBALL_BEGIN__"
    END_MARKER="__TARBALL_END__"

    sed -n "/^${START_MARKER}$/,/^${END_MARKER}$/p" "$SCRIPT_PATH" | \
        sed '1d;$d' | base64 -d > "$TEMP_TAR"

    ACTUAL_HASH="$(sha256sum "$TEMP_TAR" | awk '{print $1}')"
    if [ "$ACTUAL_HASH" != "$EXPECTED_HASH" ]; then
        echo "Error: Tarball integrity check failed"
        rm -f "$TEMP_TAR"
        exit 1
    fi

    rm -rf "$TEMP_DIR"
    mkdir -p "$TEMP_DIR"
    tar -xzf "$TEMP_TAR" -C "$TEMP_DIR" --no-same-owner --no-same-permissions
    rm -f "$TEMP_TAR"

    # Preserve modified src/constants.py
    CONSTANTS_SRC="$TEMP_DIR/src/constants.py"
    CONSTANTS_DST="$INSTALL_DIR/src/constants.py"
    if [ -f "$CONSTANTS_DST" ]; then
        if [ -f "$CONSTANTS_SRC" ]; then
            if ! cmp -s "$CONSTANTS_DST" "$CONSTANTS_SRC"; then
                echo "=== src/constants.py has been modified locally, preserving existing version ==="
                rm -f "$CONSTANTS_SRC"
            fi
        fi
    fi

    cp -a "$TEMP_DIR/." "$INSTALL_DIR/"
    rm -rf "$TEMP_DIR"

    chown -R "$ORIG_USER":"$ORIG_USER" "$INSTALL_DIR"
}

extract_code

# Determine the original user (who ran sudo)
if [ "$ORIG_USER" = "root" ]; then
    echo "Error: Cannot determine non-root user to run install.sh"
    exit 1
fi

cd "$INSTALL_DIR"

echo "=== Cleaning up corrupted pip installations ==="
rm -rf .venv

echo "=== Running installation ==="

./install.sh "${CLI_ARGS[@]}"

if [ $? -eq 0 ]; then
    echo "=== Installation Complete ==="
    rm -f "$INSTALLER_PATH"
    rm -f "$INSTALL_DIR/install.sh"
    rm -f "$INSTALL_DIR/scripts/setup_dhcp_server.sh"
    rm -f "$INSTALL_DIR/scripts/enable_internet_sharing.sh"
else
    echo "=== Installation Failed ==="
    exit 1
fi

exit 0

__TARBALL_BEGIN__
EOF

# Step 4: Append base64 tarball
echo "Step 4: Appending base64 tarball..."
cat "$TEMP_B64" >>"$OUTPUT_FILE"
echo "" >>"$OUTPUT_FILE"
echo "__TARBALL_END__" >>"$OUTPUT_FILE"

# Replace hash placeholder with actual hash
sed -i "s/<PLACEHOLDER>/$TAR_HASH/" "$OUTPUT_FILE"

# Step 5: Make executable and verify
echo "Step 5: Finalizing..."
chmod +x "$OUTPUT_FILE"
rm -f "$TEMP_TAR" "$TEMP_B64"

echo "=== Done! $OUTPUT_FILE created ==="
ls -lh "$OUTPUT_FILE"

