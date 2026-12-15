#!/bin/bash
set -euo pipefail

# Support Docker secrets as an alternative to environment variables
if [ -z "${MOOMOO_LOGIN:-}" ] && [ -f "/run/secrets/moomoo_login" ]; then
    MOOMOO_LOGIN="$(tr -d '\r\n' < /run/secrets/moomoo_login)"
fi
if [ -z "${MOOMOO_PASSWORD:-}" ] && [ -f "/run/secrets/moomoo_password" ]; then
    MOOMOO_PASSWORD="$(tr -d '\r\n' < /run/secrets/moomoo_password)"
fi

OPEND_BIN="/opt/opend/FutuOpenD"
if [ ! -f "$OPEND_BIN" ]; then
    OPEND_BIN="$(find /opt/opend -maxdepth 4 -type f -name "FutuOpenD" | head -1)"
fi
if [ -z "$OPEND_BIN" ] || [ ! -f "$OPEND_BIN" ]; then
    echo "ERROR: Could not locate FutuOpenD binary under /opt/opend" >&2
    exit 1
fi

chmod +x "$OPEND_BIN"
OPEND_DIR="$(dirname "$OPEND_BIN")"

mkdir -p /data/opend/dot_moomoo /data/logs "$OPEND_DIR/log"
# Persist ~/.com.moomoo.OpenD session/device-trust tokens across container restarts
rm -rf /root/.com.moomoo.OpenD
ln -s /data/opend/dot_moomoo /root/.com.moomoo.OpenD

# Persist AppData.dat in /data/opend so trusted device state survives image rebuilds
APPDATA_DATA="/data/opend/AppData.dat"
APPDATA_BIN="$OPEND_DIR/AppData.dat"
if [ -f "$APPDATA_DATA" ]; then
    ln -sf "$APPDATA_DATA" "$APPDATA_BIN"
elif [ -f "$APPDATA_BIN" ]; then
    cp "$APPDATA_BIN" "$APPDATA_DATA"
    ln -sf "$APPDATA_DATA" "$APPDATA_BIN"
fi

API_IP="${OPEND_API_IP:-127.0.0.1}"
API_PORT="${OPEND_API_PORT:-11111}"
TELNET_IP="${OPEND_TELNET_IP:-127.0.0.1}"
TELNET_PORT="${OPEND_TELNET_PORT:-22222}"
CONFIG_PATH="$OPEND_DIR/FutuOpenD.xml"

if [ -f "/data/opend/FutuOpenD.xml" ]; then
    cp "/data/opend/FutuOpenD.xml" "$CONFIG_PATH"
    echo "Using user-supplied /data/opend/FutuOpenD.xml"
else
    if [ -z "${MOOMOO_LOGIN:-}" ] || [ -z "${MOOMOO_PASSWORD:-}" ]; then
        echo "ERROR: Set MOOMOO_LOGIN and MOOMOO_PASSWORD (or mount /data/opend/FutuOpenD.xml)." >&2
        exit 1
    fi
    # XML-escape broker credentials: &, < and > are valid in a password but
    # would produce a malformed FutuOpenD.xml that fails to parse.
    xml_escape() {
        printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
    }
    LOGIN_XML="$(xml_escape "$MOOMOO_LOGIN")"
    PASSWORD_XML="$(xml_escape "$MOOMOO_PASSWORD")"
    cat > "$CONFIG_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<futu_opend>
    <ip>${API_IP}</ip>
    <api_port>${API_PORT}</api_port>
    <telnet_ip>${TELNET_IP}</telnet_ip>
    <telnet_port>${TELNET_PORT}</telnet_port>
    <login_account>${LOGIN_XML}</login_account>
    <login_pwd>${PASSWORD_XML}</login_pwd>
    <lang>${MOOMOO_LANG:-en}</lang>
    <log_level>${MOOMOO_LOG_LEVEL:-info}</log_level>
    <push_proto_type>0</push_proto_type>
    <price_reminder_push>1</price_reminder_push>
    <auto_hold_quote_right>1</auto_hold_quote_right>
    <future_trade_api_time_zone>UTC+8</future_trade_api_time_zone>
</futu_opend>
EOF
fi

ln -sf "$CONFIG_PATH" "$OPEND_DIR/OpenD.xml"

echo "Starting Moomoo OpenD (${API_IP}:${API_PORT}, lang=${MOOMOO_LANG:-en})"
cd "$OPEND_DIR"
LOG_FILE="/data/logs/opend-runtime.log"

# Run in foreground piping to both stdout (docker logs) and persistent log file
set -o pipefail
exec "$OPEND_BIN" -cfg_file="$CONFIG_PATH" 2>&1 | tee -a "$LOG_FILE"
