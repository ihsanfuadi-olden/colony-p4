#!/bin/bash

# Pfizer Batch Dome Initialization Script
# Wraps setup_dome.sh to process multiple device UIDs sequentially.

set -e

usage() {
    echo "Usage: $0 <DEVICE_UID_OR_FILE> [DEVICE_UID_OR_FILE ...]"
    echo ""
    echo "Arguments can be individual device UIDs or text files containing UIDs."
    echo "Example: $0 dome-abc123 dome-def456"
    echo "Example: $0 uids_to_setup.txt"
}

if [ $# -lt 1 ]; then
    usage
    exit 1
fi

RAW_ARGS=("$@")

# Resolve UIDs: check if any argument is a file, if so read it; otherwise treat as UID
UIDS=()
for ARG in "${RAW_ARGS[@]}"; do
    if [ -f "$ARG" ]; then
        echo "Reading UIDs from file: $ARG"
        while IFS= read -r line || [[ -n "$line" ]]; do
            clean_line=$(echo "$line" | sed 's/#.*//; s/^[[:space:]]*//; s/[[:space:]]*$//')
            if [ -n "$clean_line" ]; then
                UIDS+=("$clean_line")
            fi
        done < "$ARG"
    else
        UIDS+=("$ARG")
    fi
done

if [ ${#UIDS[@]} -eq 0 ]; then
    echo "Error: No device UIDs provided (directly or via file)."
    usage
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SETUP_SCRIPT="$SCRIPT_DIR/setup_dome.sh"

if [ ! -f "$SETUP_SCRIPT" ]; then
    echo "Error: setup_dome.sh not found in $SCRIPT_DIR"
    exit 1
fi

SUCCESS_LIST=()
FAILURE_LIST=()

echo "=== Starting Batch Setup for ${#UIDS[@]} device(s) ==="
echo ""

for DEVICE_UID in "${UIDS[@]}"; do
    echo "--------------------------------------------------------"
    echo ">>> Initializing DOME: $DEVICE_UID ..."

    if "$SETUP_SCRIPT" "$DEVICE_UID" --no-restart; then
        echo ">>> SUCCESS: $DEVICE_UID setup complete."
        SUCCESS_LIST+=("$DEVICE_UID")
    else
        echo ""
        echo ">>> ERROR: $DEVICE_UID setup failed."
        FAILURE_LIST+=("$DEVICE_UID")
    fi
    echo "--------------------------------------------------------"
    echo ""
done

if [ ${#SUCCESS_LIST[@]} -gt 0 ]; then
    echo "=== Restarting video-concat and video-cleanup Services ==="
    sudo systemctl restart video-concat.service
    sudo systemctl restart video-cleanup.service
else
    echo "=== No successful devices. Skipping service restart. ==="
fi

echo "=== Batch Setup Complete ==="
echo "Total devices processed: ${#UIDS[@]}"
echo "Success: ${#SUCCESS_LIST[@]}"
echo "Failure: ${#FAILURE_LIST[@]}"

if [ ${#FAILURE_LIST[@]} -gt 0 ]; then
    echo ""
    echo "Failed UIDs:"
    for DEVICE_UID in "${FAILURE_LIST[@]}"; do
        echo " - $DEVICE_UID"
    done
    exit 1
fi

exit 0

