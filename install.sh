#!/usr/bin/env bash
# TGAMERZ VPS BOT - installer for the supplied LXC/LXD Discord bot
set -Eeuo pipefail

RED='\033[0;31m'; GRN='\033[0;32m'; YEL='\033[1;33m'
CYN='\033[0;36m'; WHT='\033[1;37m'; NC='\033[0m'

step(){ echo -e "${GRN}[+]${NC} $*"; }
warn(){ echo -e "${YEL}[!]${NC} $*"; }
fail(){ echo -e "${RED}[x]${NC} $*" >&2; exit 1; }

banner(){
  clear || true
  echo -e "${CYN}"
  cat <<'EOF'
 _____ ____ ____ __  __ _____ ____  _____
|_   _/ ___/ ___|  \/  | ____|  _ \|__  /
  | || |  | |  _| |\/| |  _| | |_) | / /
  | || |__| |_| | |  | | |___|  _ < / /_
  |_| \____\____|_|  |_|_____|_| \_/____|
EOF
  echo -e "${NC}${WHT}          TGAMERZ VPS BOT INSTALLER${NC}"
  echo -e "${CYN}       LXC/LXD VPS Discord Management${NC}\n"
}

[[ $EUID -eq 0 ]] || fail "Run as root: sudo ./install.sh"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[[ -f "$SCRIPT_DIR/bot.py" ]] || fail "bot.py must be in the same directory as install.sh"

banner
echo -e "${WHT}Select operating system:${NC}"
echo "  1) Ubuntu"
echo "  2) Debian"
read -rp "Choice [1-2]: " OS_CHOICE
case "$OS_CHOICE" in 1|2) ;; *) fail "Invalid OS choice." ;; esac

echo -e "\n${WHT}Discord bot configuration${NC}"
read -rsp "Discord Bot Token: " DISCORD_TOKEN; echo
read -rp "Main Admin Discord ID: " MAIN_ADMIN_ID
read -rp "VPS Role ID (role granted after VPS creation): " VPS_USER_ROLE_ID
read -rp "Command prefix [!]: " PREFIX
PREFIX="${PREFIX:-!}"

[[ -n "$DISCORD_TOKEN" ]] || fail "Bot token cannot be empty."
[[ "$MAIN_ADMIN_ID" =~ ^[0-9]+(,[0-9]+)*$ ]] || fail "Admin ID must be numeric; multiple IDs may be comma-separated."
[[ "$VPS_USER_ROLE_ID" =~ ^[0-9]+$ ]] || fail "VPS Role ID must be a numeric Discord role ID."
[[ -n "$PREFIX" && "$PREFIX" != *" "* ]] || fail "Prefix must be non-empty and contain no spaces."

export DEBIAN_FRONTEND=noninteractive
step "Updating package lists and installing prerequisites..."
apt-get update
# Debian 13 (Trixie) does not provide the legacy lxc-utils package.
# The lxc package already provides the LXC command-line utilities.
apt-get install -y ca-certificates curl git python3 python3-venv python3-pip snapd lxc bridge-utils uidmap

if [[ "$OS_CHOICE" == "2" ]]; then
  ln -sfn /var/lib/snapd/snap /snap
fi
step "Enabling snapd..."
systemctl enable --now snapd.socket

# Debian and some VPS images do not refresh PATH after snapd is installed.
# Snap applications are normally exposed in /snap/bin (or the Debian path).
export PATH="/snap/bin:/var/lib/snapd/snap/bin:$PATH"
hash -r

if ! snap list lxd >/dev/null 2>&1; then
  step "Installing LXD snap..."
  snap install lxd
fi

# Prefer the snap launcher so installation works even when the shell PATH
# has not yet been refreshed or the /snap/bin symlink is unavailable.
lxd_command() {
  if command -v lxd >/dev/null 2>&1; then
    lxd "$@"
  elif [[ -x /snap/bin/lxd ]]; then
    /snap/bin/lxd "$@"
  elif [[ -x /var/lib/snapd/snap/bin/lxd ]]; then
    /var/lib/snapd/snap/bin/lxd "$@"
  else
    snap run lxd "$@"
  fi
}

lxc_command() {
  if command -v lxc >/dev/null 2>&1; then
    lxc "$@"
  elif [[ -x /snap/bin/lxc ]]; then
    /snap/bin/lxc "$@"
  elif [[ -x /var/lib/snapd/snap/bin/lxc ]]; then
    /var/lib/snapd/snap/bin/lxc "$@"
  else
    snap run lxd.lxc "$@"
  fi
}

step "Waiting for snap services..."
for attempt in {1..30}; do
  if snap services lxd >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

step "Initializing LXD (existing configuration will be retained)..."
if ! lxc_command info >/dev/null 2>&1; then
  lxd_command init --auto
fi

# Confirm the client can reach the daemon before continuing.
lxc_command info >/dev/null 2>&1 || fail "LXD is installed but its daemon is not responding. Check: snap services lxd"

step "Preparing isolated Python environment..."
install -d -m 0755 /opt/tgamerz-vps-bot
cp "$SCRIPT_DIR/bot.py" /opt/tgamerz-vps-bot/bot.py
python3 -m venv /opt/tgamerz-vps-bot/venv
/opt/tgamerz-vps-bot/venv/bin/pip install --upgrade pip
/opt/tgamerz-vps-bot/venv/bin/pip install discord.py requests

step "Writing protected bot configuration..."
umask 077
cat > /etc/tgamerz-vps-bot.env <<EOF
DISCORD_TOKEN=${DISCORD_TOKEN}
MAIN_ADMIN_ID=${MAIN_ADMIN_ID}
VPS_USER_ROLE_ID=${VPS_USER_ROLE_ID}
PREFIX=${PREFIX}
BOT_NAME=TGAMERZ
BOT_DEVELOPER=Tgamerz
EOF
chmod 600 /etc/tgamerz-vps-bot.env
unset DISCORD_TOKEN

step "Creating systemd service..."
cat > /etc/systemd/system/tgamerz-vps-bot.service <<'EOF'
[Unit]
Description=TGAMERZ VPS Discord Bot
After=network-online.target snapd.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/tgamerz-vps-bot
EnvironmentFile=/etc/tgamerz-vps-bot.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/tgamerz-vps-bot/venv/bin/python /opt/tgamerz-vps-bot/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now tgamerz-vps-bot.service

echo
echo -e "${GRN}TGAMERZ VPS BOT installation completed.${NC}"
echo "Status:  systemctl status tgamerz-vps-bot"
echo "Logs:    journalctl -u tgamerz-vps-bot -f"
echo "Restart: systemctl restart tgamerz-vps-bot"
echo "Config:  /etc/tgamerz-vps-bot.env"
echo
warn "In Discord, give the bot Manage Roles permission and move its highest role above the configured VPS role."
