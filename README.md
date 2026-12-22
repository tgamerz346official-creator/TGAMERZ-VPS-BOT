# TGamerz VPS Deploy 2.0

A Discord VPS deployment and management bot built around LXC/LXD.

**Brand:** TGamerz  
**Version:** 2.0  
**Embed logo:** `logo.png` (TGamerz crown/H artwork)

## Features
- Create and manage LXC/LXD VPS containers from Discord
- VPS management, resource controls and port forwarding
- Multi-node management
- Admin and main-admin controls
- Interactive command help with the TGamerz logo embedded
- Runs as a systemd service

## Requirements
- Ubuntu or Debian host with root access
- Discord bot token
- Discord user ID and VPS user role ID
- Enable the required Discord Gateway Intents in the Developer Portal

## Installation
Upload this folder to your own GitHub repository, then run:

```bash
apt update && apt install git -y
git clone https://github.com/tgamerz346official-creator/TGAMERZ-VPS-BOT.git
cd TGamerz-VPS-Deploy-2.0
chmod +x install.sh
./install.sh
```

The installer copies `logo.png` to `/root/logo.png`. The interactive help embed uses this local image as an attachment, so it does not require an image-hosting URL.

## Optional branding settings
Add these to `/root/.env` if desired:

```env
BOT_NAME=TGamerz VPS Deploy 2.0
BOT_VERSION=2.0
BOT_DEVELOPER=TGamerz
BOT_LOGO_PATH=/root/logo.png
GITHUB_REPO_URL=YOUR_GITHUB_REPOSITORY_URL
```

To show the logo as a thumbnail on other embeds too, host `logo.png` in your public GitHub repository and set `BOT_THUMBNAIL_URL` to its `raw.githubusercontent.com` URL.

## Service commands
```bash
systemctl status bot
journalctl -u bot -f
systemctl restart bot
```
