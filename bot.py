import discord
from discord.ext import commands
import asyncio
import subprocess
import json
from datetime import datetime
import shlex
import logging
import shutil
import os
from typing import Optional, List, Dict, Any
import threading
import time
import sqlite3
import random
import requests
import secrets
import string
import re
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Load environment variables
DISCORD_TOKEN = os.getenv('DISCORD_TOKEN', '')
BOT_NAME = os.getenv('BOT_NAME', 'TGamerz')
PREFIX = os.getenv('PREFIX', '!')
YOUR_SERVER_IP = os.getenv('YOUR_SERVER_IP', '127.0.0.1')

# ---- Public IP detection (used for SSH login info shown to users) ----
_cached_public_ip = None

def get_public_ip() -> str:
    """Fetch the server's public IP via ifconfig.me, caching the result.
    Falls back to YOUR_SERVER_IP env var if the lookup fails."""
    global _cached_public_ip
    if _cached_public_ip:
        return _cached_public_ip
    try:
        resp = requests.get("https://ifconfig.me/ip", timeout=5)
        ip = resp.text.strip()
        if ip:
            _cached_public_ip = ip
            return ip
    except Exception as e:
        logger.warning(f"Failed to fetch public IP from ifconfig.me: {e}")
    return YOUR_SERVER_IP
_raw_main_admin_ids = os.getenv('MAIN_ADMIN_ID', '1405866008127864852')
MAIN_ADMIN_IDS_ENV = [uid.strip() for uid in _raw_main_admin_ids.split(',') if uid.strip()]
MAIN_ADMIN_ID = int(MAIN_ADMIN_IDS_ENV[0])  # kept for backward-compat display purposes
VPS_USER_ROLE_ID = int(os.getenv('VPS_USER_ROLE_ID', '0'))
DEFAULT_STORAGE_POOL = os.getenv('DEFAULT_STORAGE_POOL', 'default')
BOT_VERSION = os.getenv('BOT_VERSION', '9.0-PRO')
BOT_DEVELOPER = os.getenv('BOT_DEVELOPER', 'Tgamerz')

# OS Options for VPS Creation and Reinstall
OS_OPTIONS = [
    {"label": "Ubuntu 20.04 LTS", "value": "ubuntu:20.04"},
    {"label": "Ubuntu 22.04 LTS", "value": "ubuntu:22.04"},
    {"label": "Ubuntu 24.04 LTS", "value": "ubuntu:24.04"},
    {"label": "Debian 10 (Buster)", "value": "images:debian/10"},
    {"label": "Debian 11 (Bullseye)", "value": "images:debian/11"},
    {"label": "Debian 12 (Bookworm)", "value": "images:debian/12"},
    {"label": "Debian 13 (Trixie)", "value": "images:debian/13"},
]

# Configure logging to file and console
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('bot.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(f'{BOT_NAME.lower()}_vps_bot')

# Database setup
def get_db():
    conn = sqlite3.connect('vps.db')
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute('''CREATE TABLE IF NOT EXISTS admins (
        user_id TEXT PRIMARY KEY
    )''')
    cur.execute('''CREATE TABLE IF NOT EXISTS main_admins (
        user_id TEXT PRIMARY KEY
    )''')
    for uid in MAIN_ADMIN_IDS_ENV:
        cur.execute('INSERT OR IGNORE INTO main_admins (user_id) VALUES (?)', (uid,))
    cur.execute('''CREATE TABLE IF NOT EXISTS nodes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        location TEXT,
        total_vps INTEGER,
        tags TEXT DEFAULT '[]',
        api_key TEXT,
        url TEXT,
        is_local INTEGER DEFAULT 0
    )''')
    # Add local node if not exists
    cur.execute('SELECT COUNT(*) FROM nodes WHERE is_local = 1')
    if cur.fetchone()[0] == 0:
        cur.execute('INSERT INTO nodes (name, location, total_vps, tags, api_key, url, is_local) VALUES (?, ?, ?, ?, ?, ?, ?)',
                    ('Local Node', 'Local', 100, '[]', None, None, 1))  # Default capacity 100
    cur.execute('''CREATE TABLE IF NOT EXISTS vps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL,
        node_id INTEGER NOT NULL DEFAULT 1,
        container_name TEXT UNIQUE NOT NULL,
        ram TEXT NOT NULL,
        cpu TEXT NOT NULL,
        storage TEXT NOT NULL,
        config TEXT NOT NULL,
        os_version TEXT DEFAULT 'ubuntu:22.04',
        status TEXT DEFAULT 'stopped',
        suspended INTEGER DEFAULT 0,
        whitelisted INTEGER DEFAULT 0,
        created_at TEXT NOT NULL,
        shared_with TEXT DEFAULT '[]',
        suspension_history TEXT DEFAULT '[]',
        root_password TEXT DEFAULT ''
    )''')
    # Migrations
    cur.execute('PRAGMA table_info(vps)')
    info = cur.fetchall()
    columns = [col[1] for col in info]
    if 'os_version' not in columns:
        cur.execute("ALTER TABLE vps ADD COLUMN os_version TEXT DEFAULT 'ubuntu:22.04'")
    if 'node_id' not in columns:
        cur.execute("ALTER TABLE vps ADD COLUMN node_id INTEGER DEFAULT 1")
    if 'root_password' not in columns:
        cur.execute("ALTER TABLE vps ADD COLUMN root_password TEXT DEFAULT ''")
    cur.execute('''CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )''')
    settings_init = [
        ('cpu_threshold', '90'),
        ('ram_threshold', '90'),
    ]
    for key, value in settings_init:
        cur.execute('INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)', (key, value))
    cur.execute('''CREATE TABLE IF NOT EXISTS port_allocations (
        user_id TEXT PRIMARY KEY,
        allocated_ports INTEGER DEFAULT 0
    )''')
    cur.execute('''CREATE TABLE IF NOT EXISTS port_forwards (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL,
        vps_container TEXT NOT NULL,
        vps_port INTEGER NOT NULL,
        host_port INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )''')
    conn.commit()
    conn.close()

def get_setting(key: str, default: Any = None):
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT value FROM settings WHERE key = ?', (key,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else default

def set_setting(key: str, value: str):
    conn = get_db()
    cur = conn.cursor()
    cur.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))
    conn.commit()
    conn.close()

def get_nodes() -> List[Dict]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT * FROM nodes')
    rows = cur.fetchall()
    conn.close()
    nodes = [dict(row) for row in rows]
    for node in nodes:
        node['tags'] = json.loads(node['tags'])
    return nodes

def get_node(node_id: int) -> Optional[Dict]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT * FROM nodes WHERE id = ?', (node_id,))
    row = cur.fetchone()
    conn.close()
    if row:
        node = dict(row)
        node['tags'] = json.loads(node['tags'])
        return node
    return None

def get_current_vps_count(node_id: int) -> int:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT COUNT(*) FROM vps WHERE node_id = ?', (node_id,))
    count = cur.fetchone()[0]
    conn.close()
    return count

def get_vps_data() -> Dict[str, List[Dict[str, Any]]]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT * FROM vps')
    rows = cur.fetchall()
    conn.close()
    data = {}
    for row in rows:
        user_id = row['user_id']
        if user_id not in data:
            data[user_id] = []
        vps = dict(row)
        vps['shared_with'] = json.loads(vps['shared_with'])
        vps['suspension_history'] = json.loads(vps['suspension_history'])
        vps['suspended'] = bool(vps['suspended'])
        vps['whitelisted'] = bool(vps['whitelisted'])
        vps['os_version'] = vps.get('os_version', 'ubuntu:22.04')
        data[user_id].append(vps)
    return data

def get_admins() -> List[str]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT user_id FROM admins')
    rows = cur.fetchall()
    conn.close()
    return [row['user_id'] for row in rows]

def get_main_admins() -> List[str]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT user_id FROM main_admins')
    rows = cur.fetchall()
    conn.close()
    ids = [row['user_id'] for row in rows]
    return ids if ids else [str(MAIN_ADMIN_ID)]

def save_main_admins():
    conn = get_db()
    cur = conn.cursor()
    cur.execute('DELETE FROM main_admins')
    for uid in main_admin_ids:
        cur.execute('INSERT INTO main_admins (user_id) VALUES (?)', (uid,))
    conn.commit()
    conn.close()

def save_vps_data():
    conn = get_db()
    cur = conn.cursor()
    for user_id, vps_list in vps_data.items():
        for vps in vps_list:
            shared_json = json.dumps(vps['shared_with'])
            history_json = json.dumps(vps['suspension_history'])
            suspended_int = 1 if vps['suspended'] else 0
            whitelisted_int = 1 if vps.get('whitelisted', False) else 0
            os_ver = vps.get('os_version', 'ubuntu:22.04')
            created_at = vps.get('created_at', datetime.now().isoformat())
            node_id = vps.get('node_id', 1)
            root_password = vps.get('root_password', '')
            if 'id' not in vps or vps['id'] is None:
                cur.execute('''INSERT INTO vps (user_id, node_id, container_name, ram, cpu, storage, config, os_version, status, suspended, whitelisted, created_at, shared_with, suspension_history, root_password)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                            (user_id, node_id, vps['container_name'], vps['ram'], vps['cpu'], vps['storage'], vps['config'],
                             os_ver, vps['status'], suspended_int, whitelisted_int,
                             created_at, shared_json, history_json, root_password))
                vps['id'] = cur.lastrowid
            else:
                cur.execute('''UPDATE vps SET user_id = ?, node_id = ?, container_name = ?, ram = ?, cpu = ?, storage = ?, config = ?, os_version = ?, status = ?, suspended = ?, whitelisted = ?, shared_with = ?, suspension_history = ?, root_password = ?
                               WHERE id = ?''',
                            (user_id, node_id, vps['container_name'], vps['ram'], vps['cpu'], vps['storage'], vps['config'],
                             os_ver, vps['status'], suspended_int, whitelisted_int, shared_json, history_json, root_password, vps['id']))
    conn.commit()
    conn.close()

def save_admin_data():
    conn = get_db()
    cur = conn.cursor()
    cur.execute('DELETE FROM admins')
    for admin_id in admin_data['admins']:
        cur.execute('INSERT INTO admins (user_id) VALUES (?)', (admin_id,))
    conn.commit()
    conn.close()

# Port forwarding functions
def get_user_allocation(user_id: str) -> int:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT allocated_ports FROM port_allocations WHERE user_id = ?', (user_id,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else 0

def get_user_used_ports(user_id: str) -> int:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT COUNT(*) FROM port_forwards WHERE user_id = ?', (user_id,))
    row = cur.fetchone()
    conn.close()
    return row[0]

def allocate_ports(user_id: str, amount: int):
    conn = get_db()
    cur = conn.cursor()
    cur.execute('INSERT OR REPLACE INTO port_allocations (user_id, allocated_ports) VALUES (?, COALESCE((SELECT allocated_ports FROM port_allocations WHERE user_id = ?), 0) + ?)', (user_id, user_id, amount))
    conn.commit()
    conn.close()

def deallocate_ports(user_id: str, amount: int):
    conn = get_db()
    cur = conn.cursor()
    cur.execute('UPDATE port_allocations SET allocated_ports = GREATEST(0, allocated_ports - ?) WHERE user_id = ?', (amount, user_id))
    conn.commit()
    conn.close()

def get_available_host_port(node_id: int) -> Optional[int]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT host_port FROM port_forwards WHERE vps_container IN (SELECT container_name FROM vps WHERE node_id = ?)', (node_id,))
    used_ports = set(row[0] for row in cur.fetchall())
    conn.close()
    for _ in range(100):
        port = random.randint(20000, 50000)
        if port not in used_ports:
            return port
    return None

async def create_port_forward(user_id: str, container: str, vps_port: int, node_id: int) -> Optional[int]:
    host_port = get_available_host_port(node_id)
    if not host_port:
        return None
    try:
        await execute_lxc(container, f"config device add {container} tcp_proxy_{host_port} proxy listen=tcp:0.0.0.0:{host_port} connect=tcp:127.0.0.1:{vps_port}", node_id=node_id)
        await execute_lxc(container, f"config device add {container} udp_proxy_{host_port} proxy listen=udp:0.0.0.0:{host_port} connect=udp:127.0.0.1:{vps_port}", node_id=node_id)
        conn = get_db()
        cur = conn.cursor()
        cur.execute('INSERT INTO port_forwards (user_id, vps_container, vps_port, host_port, created_at) VALUES (?, ?, ?, ?, ?)',
                    (user_id, container, vps_port, host_port, datetime.now().isoformat()))
        conn.commit()
        conn.close()
        return host_port
    except Exception as e:
        logger.error(f"Failed to create port forward: {e}")
        return None

async def remove_port_forward(forward_id: int, is_admin: bool = False) -> tuple[bool, Optional[str]]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT user_id, vps_container, host_port FROM port_forwards WHERE id = ?', (forward_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return False, None
    user_id, container, host_port = row
    node_id = find_node_id_for_container(container)
    try:
        await execute_lxc(container, f"config device remove {container} tcp_proxy_{host_port}", node_id=node_id)
        await execute_lxc(container, f"config device remove {container} udp_proxy_{host_port}", node_id=node_id)
        cur.execute('DELETE FROM port_forwards WHERE id = ?', (forward_id,))
        conn.commit()
        conn.close()
        return True, user_id
    except Exception as e:
        logger.error(f"Failed to remove port forward {forward_id}: {e}")
        conn.close()
        return False, None

def get_user_forwards(user_id: str) -> List[Dict]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT * FROM port_forwards WHERE user_id = ? ORDER BY created_at DESC', (user_id,))
    rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]

async def recreate_port_forwards(container_name: str) -> int:
    node_id = find_node_id_for_container(container_name)
    readded_count = 0
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT vps_port, host_port FROM port_forwards WHERE vps_container = ?', (container_name,))
    rows = cur.fetchall()
    for row in rows:
        vps_port = row['vps_port']
        host_port = row['host_port']
        try:
            await execute_lxc(container_name, f"config device add {container_name} tcp_proxy_{host_port} proxy listen=tcp:0.0.0.0:{host_port} connect=tcp:127.0.0.1:{vps_port}", node_id=node_id)
            await execute_lxc(container_name, f"config device add {container_name} udp_proxy_{host_port} proxy listen=udp:0.0.0.0:{host_port} connect=udp:127.0.0.1:{vps_port}", node_id=node_id)
            logger.info(f"Re-added port forward {host_port}->{vps_port} for {container_name}")
            readded_count += 1
        except Exception as e:
            logger.error(f"Failed to re-add port forward {host_port}->{vps_port} for {container_name}: {e}")
    conn.close()
    return readded_count

def find_node_id_for_container(container_name: str) -> int:
    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT node_id FROM vps WHERE container_name = ?', (container_name,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else 1  # Default to local

# Initialize database
init_db()

# Load data at startup
vps_data = get_vps_data()
admin_data = {'admins': get_admins()}
main_admin_ids = set(get_main_admins())

# Global settings from DB
CPU_THRESHOLD = int(get_setting('cpu_threshold', 90))
RAM_THRESHOLD = int(get_setting('ram_threshold', 90))

# Bot setup
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

# Resource monitoring settings (logging only)
resource_monitor_active = True

# Helper function to truncate text
def truncate_text(text, max_length=1024):
    if not text:
        return text
    if len(text) <= max_length:
        return text
    return text[:max_length-3] + "..."

# TGamerz logo is embedded in this file so no extra asset file is required.
_TGAMERZ_LOGO_BASE64 = (
    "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"
)
_LOGO_HTTP_SERVER = None
_LOGO_HTTP_PORT = int(os.getenv("TGAMERZ_LOGO_PORT", "8765"))
_LOGO_PUBLIC_URL = os.getenv("TGAMERZ_LOGO_PUBLIC_URL", "").strip()

class _LogoRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] != "/tgamerz-logo.webp":
            self.send_error(404)
            return
        try:
            image_data = base64.b64decode(_TGAMERZ_LOGO_BASE64)
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(image_data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(image_data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        return

def start_logo_server():
    """Serve the embedded logo so Discord can fetch it as an embed image."""
    global _LOGO_HTTP_SERVER, _LOGO_PUBLIC_URL
    if _LOGO_HTTP_SERVER is not None:
        return
    try:
        _LOGO_HTTP_SERVER = ThreadingHTTPServer(("0.0.0.0", _LOGO_HTTP_PORT), _LogoRequestHandler)
        threading.Thread(target=_LOGO_HTTP_SERVER.serve_forever, daemon=True, name="tgamerz-logo-server").start()
        if not _LOGO_PUBLIC_URL:
            public_ip = get_public_ip()
            _LOGO_PUBLIC_URL = f"http://{public_ip}:{_LOGO_HTTP_PORT}/tgamerz-logo.webp"
        logger.info("TGamerz logo endpoint started on port %s", _LOGO_HTTP_PORT)
    except OSError as exc:
        logger.exception("Could not start TGamerz logo endpoint: %s", exc)
        _LOGO_HTTP_SERVER = None

# Embed creation functions
def get_tgamerz_logo_url():
    """Return the public URL for the embedded TGamerz logo."""
    if _LOGO_PUBLIC_URL:
        return _LOGO_PUBLIC_URL
    public_ip = get_public_ip()
    return f"http://{public_ip}:{_LOGO_HTTP_PORT}/tgamerz-logo.webp"

def create_embed(title, description="", color=0x1a1a1a):
    embed = discord.Embed(
        title=truncate_text(f"🌟 {BOT_NAME} - {title}", 256),
        description=truncate_text(description, 4096),
        color=color
    )
    embed.set_thumbnail(url=get_tgamerz_logo_url())
    embed.set_footer(text=f"{BOT_NAME} VPS Manager v{BOT_VERSION} • {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                     icon_url=get_tgamerz_logo_url())
    return embed

def add_field(embed, name, value, inline=False):
    embed.add_field(
        name=truncate_text(f"▸ {name}", 256),
        value=truncate_text(value, 1024),
        inline=inline
    )
    return embed

def create_success_embed(title, description=""):
    return create_embed(title, description, color=0x00ff88)

def create_error_embed(title, description=""):
    return create_embed(title, description, color=0xff3366)

def create_info_embed(title, description=""):
    return create_embed(title, description, color=0x00ccff)

def create_warning_embed(title, description=""):
    return create_embed(title, description, color=0xffaa00)

# Admin checks
def is_admin():
    async def predicate(ctx):
        user_id = str(ctx.author.id)
        if user_id in main_admin_ids or user_id in admin_data.get("admins", []):
            return True
        raise commands.CheckFailure("You need admin permissions to use this command. Contact support.")
    return commands.check(predicate)

def is_main_admin():
    async def predicate(ctx):
        if str(ctx.author.id) in main_admin_ids:
            return True
        raise commands.CheckFailure("Only the main admin can use this command.")
    return commands.check(predicate)

# LXC command execution with multi-node support
async def execute_lxc(container_name: str, command: str, timeout=120, node_id: Optional[int] = None):
    if node_id is None:
        node_id = find_node_id_for_container(container_name)
    node = get_node(node_id)
    
    if not node:
        raise Exception(f"Node {node_id} not found")
    
    full_command = f"lxc {command}"
    
    if node['is_local']:
        try:
            cmd = shlex.split(full_command)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise asyncio.TimeoutError(f"Command timed out after {timeout} seconds")
            
            if proc.returncode != 0:
                error = stderr.decode().strip() if stderr else "Command failed with no error output"
                # Add more context to error
                raise Exception(f"Local LXC command failed: {error}\nCommand: {full_command}")
            return stdout.decode().strip() if stdout else True
        except asyncio.TimeoutError as te:
            logger.error(f"LXC command timed out: {full_command} - {str(te)}")
            raise
        except Exception as e:
            logger.error(f"LXC Error: {full_command} - {str(e)}")
            raise
    else:
        url = f"{node['url']}/api/execute"
        data = {"command": full_command}
        params = {"api_key": node["api_key"]}
        try:
            response = requests.post(url, json=data, params=params, timeout=timeout)
            
            # Try to get detailed error information
            try:
                error_detail = response.json()
                if 'detail' in error_detail:
                    error_msg = error_detail['detail']
                elif 'error' in error_detail:
                    error_msg = error_detail['error']
                else:
                    error_msg = response.text
            except:
                error_msg = response.text
            
            response.raise_for_status()
            
            res = response.json()
            if res.get("returncode", 1) != 0:
                stderr = res.get("stderr", "Command failed")
                # Add more context to remote error
                raise Exception(f"Remote LXC command failed on {node['name']}: {stderr}\nCommand: {full_command}")
            return res.get("stdout", True)
            
        except requests.exceptions.RequestException as e:
            logger.error(f"Remote LXC error on node {node['name']} ({url}): {str(e)}")
            # Include URL and status code if available
            if hasattr(e.response, 'status_code'):
                raise Exception(f"Remote execution failed on {node['name']}: HTTP {e.response.status_code} - {str(e)}")
            else:
                raise Exception(f"Remote execution failed on {node['name']}: {str(e)}")

async def safe_start_container(container_name: str, node_id: int):
    """Starts a container, treating 'already running' as a success instead of an error."""
    try:
        await execute_lxc(container_name, f"start {container_name}", node_id=node_id)
    except Exception as e:
        err_text = str(e).lower()
        if "already running" in err_text or "is running" in err_text:
            logger.info(f"{container_name} was already running; treating start as success.")
        else:
            raise

# Apply LXC config
async def apply_lxc_config(container_name: str, node_id: int):
    try:
        await execute_lxc(container_name, f"config set {container_name} security.nesting true", node_id=node_id)
        await execute_lxc(container_name, f"config set {container_name} security.privileged true", node_id=node_id)
        await execute_lxc(container_name, f"config set {container_name} security.syscalls.intercept.mknod true", node_id=node_id)
        await execute_lxc(container_name, f"config set {container_name} security.syscalls.intercept.setxattr true", node_id=node_id)
        await execute_lxc(container_name, f"config set {container_name} linux.kernel_modules overlay,loop,nf_nat,ip_tables,ip6_tables,netlink_diag,br_netfilter", node_id=node_id)
        try:
            await execute_lxc(container_name, f"config device add {container_name} fuse unix-char path=/dev/fuse", node_id=node_id)
        except:
            pass
        raw_lxc_config = (
            "lxc.apparmor.profile = unconfined\n"
            "lxc.apparmor.allow_nesting = 1\n"
            "lxc.apparmor.allow_incomplete = 1\n"
            "\n"
            "lxc.cap.drop =\n"
            "lxc.cgroup.devices.allow = a\n"
            "lxc.cgroup2.devices.allow = a\n"
            "\n"
            "lxc.mount.auto = proc:rw sys:rw cgroup:rw shmounts:rw\n"
            "\n"
            "lxc.mount.entry = /dev/fuse dev/fuse none bind,create=file 0 0\n"
        )
        await execute_lxc(container_name, f"config set {container_name} raw.lxc '{raw_lxc_config}'", node_id=node_id)
        logger.info(f"LXC permissions applied to {container_name} on node {node_id}")
    except Exception as e:
        logger.error(f"Failed to apply LXC config to {container_name}: {e}")

# Apply internal permissions
async def apply_internal_permissions(container_name: str, node_id: int):
    try:
        await asyncio.sleep(8)
        commands = [
            "mkdir -p /etc/sysctl.d/",
            "echo 'net.ipv4.ip_unprivileged_port_start=0' > /etc/sysctl.d/99-custom.conf",
            "echo 'net.ipv4.ping_group_range=0 2147483647' >> /etc/sysctl.d/99-custom.conf",
            "echo 'fs.inotify.max_user_watches=524288' >> /etc/sysctl.d/99-custom.conf",
            "echo 'kernel.unprivileged_userns_clone=1' >> /etc/sysctl.d/99-custom.conf",
            "sysctl -p /etc/sysctl.d/99-custom.conf || true"
        ]
        for cmd in commands:
            try:
                await execute_lxc(container_name, f"exec {container_name} -- bash -c \"{cmd}\"", node_id=node_id)
            except Exception as cmd_error:
                logger.warning(f"Command failed in {container_name}: {cmd} - {cmd_error}")
        logger.info(f"Internal permissions applied to {container_name}")
    except Exception as e:
        logger.error(f"Failed to apply internal permissions to {container_name}: {e}")

def generate_password(length: int = 16) -> str:
    """Generate a random alnum-only password (safe to embed in shell commands)."""
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))

async def setup_ssh_access(container_name: str, node_id: int) -> str:
    """Installs openssh-server, sets a random root password, and enables
    password-based root SSH login inside the container. Returns the password."""
    password = generate_password()
    commands = [
        "DEBIAN_FRONTEND=noninteractive apt-get update -y",
        "DEBIAN_FRONTEND=noninteractive apt-get install -y openssh-server",
        f"echo 'root:{password}' | chpasswd",
        "printf 'PermitRootLogin yes\\nPasswordAuthentication yes\\n\\n' | cat - /etc/ssh/sshd_config > /tmp/sshd_config.new && mv /tmp/sshd_config.new /etc/ssh/sshd_config",
        "mkdir -p /run/sshd",
        "systemctl enable ssh 2>/dev/null || systemctl enable sshd 2>/dev/null || true",
        "systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || service ssh restart 2>/dev/null || service sshd restart 2>/dev/null || true"
    ]
    for cmd in commands:
        try:
            await execute_lxc(container_name, f"exec {container_name} -- bash -c \"{cmd}\"", node_id=node_id, timeout=180)
        except Exception as cmd_error:
            logger.warning(f"SSH setup command failed in {container_name}: {cmd} - {cmd_error}")
    return password

# ---------------------------------------------------------------------------
# Pinggy.io SSH tunnel system (replaces local port-forwarding for VPS SSH)
# ---------------------------------------------------------------------------
PINGGY_LOG_PATH = "/root/.pinggy_tunnel.log"

def parse_pinggy_address(log_text: str) -> Optional[str]:
    """Extracts host:port from Pinggy's tcp:// forwarding line, stripping the tcp:// prefix."""
    if not log_text:
        return None
    match = re.search(r'tcp://([\w\.\-]+):(\d+)', log_text, re.IGNORECASE)
    if match:
        return f"{match.group(1)}:{match.group(2)}"
    return None

async def establish_pinggy_tunnel(container_name: str, node_id: int, retries: int = 4, wait_seconds: int = 5) -> Optional[str]:
    """
    Runs 'ssh -p 443 -R0:localhost:22 qr+tcp@free.pinggy.io' inside the container
    (equivalent to: lxc exec <container> -- bash, then running that ssh command and
    accepting the host-key prompt with 'yes' automatically), as a persistent background
    tunnel. Returns the assigned 'host:port' (with the tcp:// prefix stripped), or None
    if the address could not be determined.
    """
    try:
        # Make sure an SSH client exists inside the container
        await execute_lxc(
            container_name,
            f"exec {container_name} -- bash -c \"command -v ssh >/dev/null || (DEBIAN_FRONTEND=noninteractive apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y openssh-client)\"",
            node_id=node_id, timeout=180
        )
    except Exception as e:
        logger.warning(f"Pinggy: couldn't verify/install ssh client in {container_name}: {e}")

    # Kill any previous tunnel and clear the old log
    try:
        await execute_lxc(
            container_name,
            f"exec {container_name} -- bash -c \"pkill -f 'free.pinggy.io' >/dev/null 2>&1; rm -f {PINGGY_LOG_PATH}\"",
            node_id=node_id
        )
    except Exception:
        pass

    # Start the tunnel in the background. -o StrictHostKeyChecking=no auto-accepts the
    # host key prompt (the 'always yes' behavior), so it never blocks waiting for input.
    tunnel_cmd = (
        "setsid nohup ssh -p 443 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
        "-o ServerAliveInterval=30 -R0:localhost:22 qr+tcp@free.pinggy.io "
        f"> {PINGGY_LOG_PATH} 2>&1 < /dev/null & disown"
    )
    try:
        await execute_lxc(
            container_name,
            f"exec {container_name} -- bash -c \"{tunnel_cmd}\"",
            node_id=node_id
        )
    except Exception as e:
        logger.error(f"Pinggy: failed to start tunnel in {container_name}: {e}")
        return None

    # Poll the log until the tcp:// address shows up
    for attempt in range(retries):
        await asyncio.sleep(wait_seconds)
        try:
            log_output = await execute_lxc(
                container_name,
                f"exec {container_name} -- cat {PINGGY_LOG_PATH}",
                node_id=node_id
            )
        except Exception:
            log_output = ""
        address = parse_pinggy_address(log_output if isinstance(log_output, str) else "")
        if address:
            return address
    logger.warning(f"Pinggy: no tunnel address found for {container_name} after {retries} attempts")
    return None

# Resolve the VPS owner role configured during installation.
async def get_or_create_vps_role(guild):
    global VPS_USER_ROLE_ID

    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        logger.error("Bot lacks Manage Roles permission; cannot assign VPS role.")
        return None

    if not VPS_USER_ROLE_ID:
        logger.error("VPS_USER_ROLE_ID is not configured.")
        return None

    role = guild.get_role(VPS_USER_ROLE_ID)
    if role is None:
        logger.error(f"Configured VPS role ID {VPS_USER_ROLE_ID} was not found in {guild.name}.")
        return None

    if role >= me.top_role:
        logger.error(f"Configured VPS role {role.id} is not below the bot's highest role.")
        return None

    return role

# Host resource functions
def get_host_cpu_usage():
    try:
        if shutil.which("mpstat"):
            result = subprocess.run(['mpstat', '1', '1'], capture_output=True, text=True)
            output = result.stdout
            for line in output.split('\n'):
                if 'all' in line and '%' in line:
                    parts = line.split()
                    idle = float(parts[-1])
                    return 100.0 - idle
        else:
            result = subprocess.run(['top', '-bn1'], capture_output=True, text=True)
            output = result.stdout
            for line in output.split('\n'):
                if '%Cpu(s):' in line:
                    parts = line.split()
                    us = float(parts[1])
                    sy = float(parts[3])
                    ni = float(parts[5])
                    id_ = float(parts[7])
                    wa = float(parts[9])
                    hi = float(parts[11])
                    si = float(parts[13])
                    st = float(parts[15])
                    usage = us + sy + ni + wa + hi + si + st
                    return usage
        return 0.0
    except Exception as e:
        logger.error(f"Error getting CPU usage: {e}")
        return 0.0

def get_host_ram_usage():
    try:
        result = subprocess.run(['free', '-m'], capture_output=True, text=True)
        lines = result.stdout.splitlines()
        if len(lines) > 1:
            mem = lines[1].split()
            total = int(mem[1])
            used = int(mem[2])
            return (used / total * 100) if total > 0 else 0.0
        return 0.0
    except Exception as e:
        logger.error(f"Error getting RAM usage: {e}")
        return 0.0

async def get_host_stats(node_id: int) -> Dict:
    node = get_node(node_id)
    if node['is_local']:
        return {"cpu": get_host_cpu_usage(), "ram": get_host_ram_usage()}
    else:
        url = f"{node['url']}/api/get_host_stats"
        params = {"api_key": node["api_key"]}
        try:
            response = requests.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f"Failed to get host stats from node {node['name']}: {e}")
            return {"cpu": 0.0, "ram": 0.0}

def resource_monitor():
    global resource_monitor_active
    backup_interval = 3600
    last_backup = time.time()
    while resource_monitor_active:
        try:
            nodes = get_nodes()
            for node in nodes:
                stats = asyncio.run(get_host_stats(node['id']))
                cpu = stats['cpu']
                ram = stats['ram']
                logger.info(f"Node {node['name']}: CPU {cpu:.1f}%, RAM {ram:.1f}%")
                if cpu > CPU_THRESHOLD or ram > RAM_THRESHOLD:
                    logger.warning(f"Node {node['name']} exceeded thresholds (CPU: {CPU_THRESHOLD}%, RAM: {RAM_THRESHOLD}%). Manual intervention required.")
            if time.time() - last_backup > backup_interval:
                backup_name = f"vps_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
                try:
                    shutil.copy('vps.db', backup_name)
                    if os.path.exists('vps.db-wal'):
                        shutil.copy('vps.db-wal', f"{backup_name}-wal")
                    if os.path.exists('vps.db-shm'):
                        shutil.copy('vps.db-shm', f"{backup_name}-shm")
                    logger.info(f"Database backup created: {backup_name}")
                    last_backup = time.time()
                except Exception as e:
                    logger.error(f"Failed to create DB backup: {e}")
            time.sleep(60)
        except Exception as e:
            logger.error(f"Error in resource monitor: {e}")
            time.sleep(60)

# Start resource monitoring thread
monitor_thread = threading.Thread(target=resource_monitor, daemon=True)
monitor_thread.start()

# Container stats with multi-node
async def get_container_stats(container_name: str, node_id: Optional[int] = None) -> Dict:
    if node_id is None:
        node_id = find_node_id_for_container(container_name)
    node = get_node(node_id)
    if node['is_local']:
        status = await get_container_status_local(container_name)
        cpu = await get_container_cpu_pct_local(container_name)
        ram = await get_container_ram_local(container_name)
        disk = await get_container_disk_local(container_name)
        uptime = await get_container_uptime_local(container_name)
        return {"status": status, "cpu": cpu, "ram": ram, "disk": disk, "uptime": uptime}
    else:
        url = f"{node['url']}/api/get_container_stats"
        data = {"container": container_name}
        params = {"api_key": node["api_key"]}
        try:
            response = requests.post(url, json=data, params=params)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f"Failed to get container stats from node {node['name']}: {e}")
            return {"status": "unknown", "cpu": 0.0, "ram": {"used": 0, "total": 0, "pct": 0.0}, "disk": "Unknown", "uptime": "Unknown"}

async def get_container_status_local(container_name: str):
    try:
        proc = await asyncio.create_subprocess_exec(
            "lxc", "info", container_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        output = stdout.decode()
        for line in output.splitlines():
            if line.startswith("Status: "):
                return line.split(": ", 1)[1].strip().lower()
        return "unknown"
    except Exception:
        return "unknown"

async def get_container_cpu_pct_local(container_name: str):
    try:
        proc = await asyncio.create_subprocess_exec(
            "lxc", "exec", container_name, "--", "top", "-bn1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        output = stdout.decode()
        for line in output.splitlines():
            if '%Cpu(s):' in line:
                parts = line.split()
                us = float(parts[1])
                sy = float(parts[3])
                ni = float(parts[5])
                id_ = float(parts[7])
                wa = float(parts[9])
                hi = float(parts[11])
                si = float(parts[13])
                st = float(parts[15])
                return us + sy + ni + wa + hi + si + st
        return 0.0
    except Exception as e:
        logger.error(f"Error getting CPU for {container_name}: {e}")
        return 0.0

async def get_container_ram_local(container_name: str):
    try:
        proc = await asyncio.create_subprocess_exec(
            "lxc", "exec", container_name, "--", "free", "-m",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        lines = stdout.decode().splitlines()
        if len(lines) > 1:
            parts = lines[1].split()
            total = int(parts[1])
            used = int(parts[2])
            pct = (used / total * 100) if total > 0 else 0.0
            return {'used': used, 'total': total, 'pct': pct}
        return {'used': 0, 'total': 0, 'pct': 0.0}
    except Exception as e:
        logger.error(f"Error getting RAM for {container_name}: {e}")
        return {'used': 0, 'total': 0, 'pct': 0.0}

async def get_container_disk_local(container_name: str):
    try:
        proc = await asyncio.create_subprocess_exec(
            "lxc", "exec", container_name, "--", "df", "-h", "/",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        lines = stdout.decode().splitlines()
        for line in lines:
            if '/dev/' in line and ' /' in line:
                parts = line.split()
                if len(parts) >= 5:
                    used = parts[2]
                    size = parts[1]
                    perc = parts[4]
                    return f"{used}/{size} ({perc})"
        return "Unknown"
    except Exception:
        return "Unknown"

async def get_container_uptime_local(container_name: str):
    try:
        proc = await asyncio.create_subprocess_exec(
            "lxc", "exec", container_name, "--", "uptime",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        return stdout.decode().strip() if stdout else "Unknown"
    except Exception:
        return "Unknown"

async def get_container_status(container_name: str, node_id: Optional[int] = None):
    stats = await get_container_stats(container_name, node_id)
    return stats['status']

async def get_container_cpu(container_name: str, node_id: Optional[int] = None):
    stats = await get_container_stats(container_name, node_id)
    return f"{stats['cpu']:.1f}%"

async def get_container_cpu_pct(container_name: str, node_id: Optional[int] = None):
    stats = await get_container_stats(container_name, node_id)
    return stats['cpu']

async def get_container_memory(container_name: str, node_id: Optional[int] = None):
    stats = await get_container_stats(container_name, node_id)
    ram = stats['ram']
    return f"{ram['used']}/{ram['total']} MB ({ram['pct']:.1f}%)"

async def get_container_ram_pct(container_name: str, node_id: Optional[int] = None):
    stats = await get_container_stats(container_name, node_id)
    return stats['ram']['pct']

async def get_container_disk(container_name: str, node_id: Optional[int] = None):
    stats = await get_container_stats(container_name, node_id)
    return stats['disk']

async def get_container_uptime(container_name: str, node_id: Optional[int] = None):
    stats = await get_container_stats(container_name, node_id)
    return stats['uptime']

def get_uptime():
    try:
        result = subprocess.run(['uptime'], capture_output=True, text=True)
        return result.stdout.strip()
    except Exception:
        return "Unknown"

# Try to detect default storage pool or use common defaults
def get_default_storage_pool():
    try:
        result = subprocess.run(['lxc', 'storage', 'list', '--format', 'csv'], 
                              capture_output=True, text=True)
        lines = result.stdout.strip().split('\n')
        if lines and lines[0]:
            # Get first storage pool
            return lines[0].split(',')[0]
    except:
        pass
    return "default"  # Fallback to 'default'

DEFAULT_STORAGE_POOL = os.getenv('DEFAULT_STORAGE_POOL', get_default_storage_pool())

# Bot events
@bot.event
async def on_ready():
    start_logo_server()
    logger.info(f'{bot.user} has connected to Discord!')
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=f"{BOT_NAME} VPS Manager"))
    logger.info(f"{BOT_NAME} Bot is ready!")

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(embed=create_error_embed("Missing Argument", "Please check command usage with `!help`."))
    elif isinstance(error, commands.BadArgument):
        await ctx.send(embed=create_error_embed("Invalid Argument", "Please check your input and try again."))
    elif isinstance(error, commands.CheckFailure):
        error_msg = str(error) if str(error) else "You need admin permissions for this command. Contact support."
        await ctx.send(embed=create_error_embed("Access Denied", error_msg))
    elif isinstance(error, discord.NotFound):
        await ctx.send(embed=create_error_embed("Error", "The requested resource was not found. Please try again."))
    else:
        logger.error(f"Command error: {error}")
        await ctx.send(embed=create_error_embed("System Error", "An unexpected error occurred. Support has been notified."))

# Bot commands
@bot.command(name='ping')
async def ping(ctx):
    latency = round(bot.latency * 1000)
    embed = create_success_embed("Pong!", f"{BOT_NAME} Bot latency: {latency}ms")
    await ctx.send(embed=embed)

@bot.command(name='uptime')
async def uptime(ctx):
    up = get_uptime()
    embed = create_info_embed("Host Uptime", up)
    await ctx.send(embed=embed)

@bot.command(name='thresholds')
@is_admin()
async def thresholds(ctx):
    embed = create_info_embed("Resource Thresholds", f"**CPU:** {CPU_THRESHOLD}%\n**RAM:** {RAM_THRESHOLD}%")
    await ctx.send(embed=embed)

@bot.command(name='set-threshold')
@is_admin()
async def set_threshold(ctx, cpu: int, ram: int):
    global CPU_THRESHOLD, RAM_THRESHOLD
    if cpu < 0 or ram < 0:
        await ctx.send(embed=create_error_embed("Invalid Thresholds", "Thresholds must be non-negative."))
        return
    CPU_THRESHOLD = cpu
    RAM_THRESHOLD = ram
    set_setting('cpu_threshold', str(cpu))
    set_setting('ram_threshold', str(ram))
    embed = create_success_embed("Thresholds Updated", f"**CPU:** {cpu}%\n**RAM:** {ram}%")
    await ctx.send(embed=embed)

@bot.command(name='set-status')
@is_admin()
async def set_status(ctx, activity_type: str, *, name: str):
    types = {
        'playing': discord.ActivityType.playing,
        'watching': discord.ActivityType.watching,
        'listening': discord.ActivityType.listening,
        'streaming': discord.ActivityType.streaming,
    }
    if activity_type.lower() not in types:
        await ctx.send(embed=create_error_embed("Invalid Type", "Valid types: playing, watching, listening, streaming"))
        return
    await bot.change_presence(activity=discord.Activity(type=types[activity_type.lower()], name=name))
    embed = create_success_embed("Status Updated", f"Set to {activity_type}: {name}")
    await ctx.send(embed=embed)

@bot.command(name="myvps")
async def my_vps(ctx):
    user_id = str(ctx.author.id)
    vps_list = vps_data.get(user_id, [])

    # ─── No VPS Case ───────────────────────────────────────────
    if not vps_list:
        embed = create_error_embed(
            "❌ No VPS Found",
            f"You don’t have any **{BOT_NAME} VPS** yet."
        )
        embed.add_field(
            name="🚀 Quick Actions",
            value=(
                f"• `{PREFIX}manage` – Manage VPS\n"
                f"• Contact an admin to request a VPS"
            ),
            inline=False
        )
        await ctx.send(embed=embed)
        return

    # ─── Embed ────────────────────────────────────────────────
    embed = create_info_embed(
        title="🖥️ My VPS Dashboard",
        description="Your personal VPS overview"
    )

    total_vps = len(vps_list)
    running = suspended = whitelisted = 0
    vps_cards = []

    # ─── VPS Processing ───────────────────────────────────────
    for i, vps in enumerate(vps_list, start=1):
        node = get_node(vps.get("node_id"))
        node_name = node["name"] if node else "Unknown"

        config = vps.get("config", "Custom")
        ram = vps.get("ram", "0GB")
        cpu = vps.get("cpu", "0")
        storage = vps.get("storage", "0GB")

        if vps.get("suspended"):
            status = "⛔ SUSPENDED"
            suspended += 1
        elif vps.get("status") == "running":
            status = "🟢 RUNNING"
            running += 1
        else:
            status = "🔴 STOPPED"

        if vps.get("whitelisted"):
            whitelisted += 1

        vps_cards.append(
            f"**{i}.** `{vps['container_name']}`\n"
            f"{status} • `{config}`\n"
            f"⚙️ `{ram}` RAM • `{cpu}` CPU • `{storage}` Disk\n"
            f"📍 Node: `{node_name}`"
        )

    # ─── Row 1 : Summary ──────────────────────────────────────
    embed.add_field(
        name="📊 Summary",
        value=(
            f"🖥️ `{total_vps}` VPS\n"
            f"🟢 `{running}` Running\n"
            f"⛔ `{suspended}` Suspended\n"
            f"✅ `{whitelisted}` Whitelisted"
        ),
        inline=True
    )

    embed.add_field(
        name="⚡ Quick Actions",
        value=(
            f"`{PREFIX}manage`\n"
            f"`{PREFIX}reinstall`\n"
            f"`{PREFIX}status`"
        ),
        inline=True
    )

    embed.add_field(
        name="🧭 Tip",
        value="Use **manage** to control your VPS",
        inline=True
    )

    # ─── VPS Cards (Full Width) ───────────────────────────────
    vps_text = "\n\n".join(vps_cards)
    for i in range(0, len(vps_text), 1024):
        embed.add_field(
            name="🖥️ Your VPS",
            value=vps_text[i:i + 1024],
            inline=False
        )

    embed.set_footer(text=f"{BOT_NAME} • VPS Control Panel")
    embed.timestamp = ctx.message.created_at

    await ctx.send(embed=embed)

@bot.command(name='lxc-list')
@is_admin()
async def lxc_list(ctx, node_id: int = 1):
    try:
        result = await execute_lxc("", "list", node_id=node_id)
        node = get_node(node_id)
        embed = create_info_embed(f"LXC Containers List on {node['name']}", result)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Error", str(e)))

class NodeSelectView(discord.ui.View):
    def __init__(self, ram: int, cpu: int, disk: int, user: discord.Member, ctx):
        super().__init__(timeout=300)
        self.ram = ram
        self.cpu = cpu
        self.disk = disk
        self.user = user
        self.ctx = ctx
        nodes = get_nodes()
        options = []
        for n in nodes:
            current_count = get_current_vps_count(n['id'])
            if current_count < n['total_vps']:
                options.append(discord.SelectOption(label=n['name'], value=str(n['id']), description=f"{n['location']} - Available: {n['total_vps'] - current_count}"))
        if not options:
            self.add_item(discord.ui.Select(placeholder="No available nodes", disabled=True))
        else:
            self.select = discord.ui.Select(placeholder="Select a Node for the VPS", options=options)
            self.select.callback = self.select_node
            self.add_item(self.select)

    async def select_node(self, interaction: discord.Interaction):
        if str(interaction.user.id) != str(self.ctx.author.id):
            await interaction.response.send_message(embed=create_error_embed("Access Denied", "Only the command author can select."), ephemeral=True)
            return
        node_id = int(self.select.values[0])
        self.select.disabled = True
        await interaction.response.edit_message(view=self)
        os_view = OSSelectView(self.ram, self.cpu, self.disk, self.user, self.ctx, node_id)
        await interaction.followup.send(embed=create_info_embed("Select OS", "Choose the OS for the VPS."), view=os_view)

class OSSelectView(discord.ui.View):
    def __init__(self, ram: int, cpu: int, disk: int, user: discord.Member, ctx, node_id: int):
        super().__init__(timeout=300)
        self.ram = ram
        self.cpu = cpu
        self.disk = disk
        self.user = user
        self.ctx = ctx
        self.node_id = node_id
        self.select = discord.ui.Select(
            placeholder="Select an OS for the VPS",
            options=[discord.SelectOption(label=o["label"], value=o["value"]) for o in OS_OPTIONS]
        )
        self.select.callback = self.select_os
        self.add_item(self.select)

    async def select_os(self, interaction: discord.Interaction):
        if str(interaction.user.id) != str(self.ctx.author.id):
            await interaction.response.send_message(embed=create_error_embed("Access Denied", "Only the command author can select."), ephemeral=True)
            return
        os_version = self.select.values[0]
        self.select.disabled = True
        creating_embed = create_info_embed("Creating VPS", f"Deploying {os_version} VPS for {self.user.mention} on node {self.node_id}...")
        await interaction.response.edit_message(embed=creating_embed, view=self)
        user_id = str(self.user.id)
        if user_id not in vps_data:
            vps_data[user_id] = []
        vps_count = len(vps_data[user_id]) + 1
        container_name = f"{BOT_NAME.lower()}-vps-{user_id}-{vps_count}"
        ram_mb = self.ram * 1024
        try:
            await execute_lxc(container_name, f"init {os_version} {container_name} -s {DEFAULT_STORAGE_POOL}", node_id=self.node_id)
            await execute_lxc(container_name, f"config set {container_name} limits.memory {ram_mb}MB", node_id=self.node_id)
            await execute_lxc(container_name, f"config set {container_name} limits.cpu {self.cpu}", node_id=self.node_id)
            await execute_lxc(container_name, f"config device set {container_name} root size={self.disk}GB", node_id=self.node_id)
            await apply_lxc_config(container_name, self.node_id)
            await safe_start_container(container_name, self.node_id)
            await apply_internal_permissions(container_name, self.node_id)
            root_password = await setup_ssh_access(container_name, self.node_id)
            pinggy_address = await establish_pinggy_tunnel(container_name, self.node_id)
            config_str = f"{self.ram}GB RAM / {self.cpu} CPU / {self.disk}GB Disk"
            vps_info = {
                "container_name": container_name,
                "node_id": self.node_id,
                "ram": f"{self.ram}GB",
                "cpu": str(self.cpu),
                "storage": f"{self.disk}GB",
                "config": config_str,
                "os_version": os_version,
                "status": "running",
                "suspended": False,
                "whitelisted": False,
                "suspension_history": [],
                "created_at": datetime.now().isoformat(),
                "shared_with": [],
                "root_password": root_password,
                "pinggy_address": pinggy_address,
                "id": None
            }
            vps_data[user_id].append(vps_info)
            save_vps_data()
            if self.ctx.guild:
                vps_role = await get_or_create_vps_role(self.ctx.guild)
                if vps_role:
                    try:
                        await self.user.add_roles(vps_role, reason=f"{BOT_NAME} VPS ownership granted")
                    except discord.Forbidden:
                        logger.warning(f"Failed to assign VPS role to {self.user.name}")
            success_embed = create_success_embed("VPS Created Successfully")
            add_field(success_embed, "Owner", self.user.mention, True)
            add_field(success_embed, "VPS ID", f"#{vps_count}", True)
            add_field(success_embed, "Container", f"`{container_name}`", True)
            add_field(success_embed, "Node", get_node(self.node_id)['name'], True)
            add_field(success_embed, "Resources", f"**RAM:** {self.ram}GB\n**CPU:** {self.cpu} Cores\n**Storage:** {self.disk}GB", False)
            add_field(success_embed, "OS", os_version, True)
            add_field(success_embed, "Features", "Nesting, Privileged, FUSE, Kernel Modules (Docker Ready), Unprivileged Ports from 0", False)
            add_field(success_embed, "Disk Note", "Run `sudo resize2fs /` inside VPS if needed to expand filesystem.", False)
            await interaction.followup.send(embed=success_embed)
            dm_embed = create_success_embed("VPS Created!", f"Your VPS has been successfully deployed by an admin!")
            add_field(dm_embed, "VPS Details", f"**VPS ID:** #{vps_count}\n**Container Name:** `{container_name}`\n**Configuration:** {config_str}\n**Status:** Running\n**OS:** {os_version}\n**Created:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", False)
            if pinggy_address:
                tunnel_host, tunnel_port = pinggy_address.split(":")
                add_field(dm_embed, "🔑 SSH Login", f"**Host:** `{tunnel_host}`\n**Port:** `{tunnel_port}`\n**User:** `root`\n**Password:** `{root_password}`\n\n```ssh root@{tunnel_host} -p {tunnel_port}```", False)
            else:
                add_field(dm_embed, "🔑 Root Password", f"`{root_password}`\n⚠️ SSH tunnel setup failed — use `{PREFIX}manage` → 🔌 Reconnect Tunnel to try again.", False)
            add_field(dm_embed, "Management", f"• Use `{PREFIX}manage` to start/stop/reinstall your VPS\n• Use `{PREFIX}manage` → SSH for terminal access\n• Contact admin for upgrades or issues", False)
            add_field(dm_embed, "Important Notes", "• Full root access via SSH\n• Docker-ready with nesting and privileged mode\n• Back up your data regularly\n• Change your root password after first login", False)
            try:
                await self.user.send(embed=dm_embed)
            except discord.Forbidden:
                await self.ctx.send(embed=create_info_embed("Notification Failed", f"Couldn't send DM to {self.user.mention}. Please ensure DMs are enabled."))
        except Exception as e:
            error_embed = create_error_embed("Creation Failed", f"Error: {str(e)}")
            await interaction.followup.send(embed=error_embed)

@bot.command(name='create')
@is_admin()
async def create_vps(ctx, ram: int, cpu: int, disk: int, user: discord.Member):
    if ram <= 0 or cpu <= 0 or disk <= 0:
        await ctx.send(embed=create_error_embed("Invalid Specs", "RAM, CPU, and Disk must be positive integers."))
        return
    embed = create_info_embed("VPS Creation", f"Creating VPS for {user.mention} with {ram}GB RAM, {cpu} CPU cores, {disk}GB Disk.\nSelect node below.")
    view = NodeSelectView(ram, cpu, disk, user, ctx)
    await ctx.send(embed=embed, view=view)

class ReinstallOSSelectView(discord.ui.View):
    def __init__(self, parent_view, container_name, owner_id, actual_idx, ram_gb, cpu, storage_gb, node_id):
        super().__init__(timeout=300)
        self.parent_view = parent_view
        self.container_name = container_name
        self.owner_id = owner_id
        self.actual_idx = actual_idx
        self.ram_gb = ram_gb
        self.cpu = cpu
        self.storage_gb = storage_gb
        self.node_id = node_id
        self.select = discord.ui.Select(
            placeholder="Select an OS for the reinstall",
            options=[discord.SelectOption(label=o["label"], value=o["value"]) for o in OS_OPTIONS]
        )
        self.select.callback = self.select_os
        self.add_item(self.select)

    async def select_os(self, interaction: discord.Interaction):
        os_version = self.select.values[0]
        self.select.disabled = True
        creating_embed = create_info_embed("Reinstalling VPS", f"Deploying {os_version} for `{self.container_name}`...")
        await interaction.response.edit_message(embed=creating_embed, view=self)
        ram_mb = self.ram_gb * 1024
        try:
            # No need to delete again; already deleted in confirmation
            await execute_lxc(self.container_name, f"init {os_version} {self.container_name} -s {DEFAULT_STORAGE_POOL}", node_id=self.node_id)
            await execute_lxc(self.container_name, f"config set {self.container_name} limits.memory {ram_mb}MB", node_id=self.node_id)
            await execute_lxc(self.container_name, f"config set {self.container_name} limits.cpu {self.cpu}", node_id=self.node_id)
            await execute_lxc(self.container_name, f"config device set {self.container_name} root size={self.storage_gb}GB", node_id=self.node_id)
            await apply_lxc_config(self.container_name, self.node_id)
            await execute_lxc(self.container_name, f"start {self.container_name}", node_id=self.node_id)
            await apply_internal_permissions(self.container_name, self.node_id)
            root_password = await setup_ssh_access(self.container_name, self.node_id)
            pinggy_address = await establish_pinggy_tunnel(self.container_name, self.node_id)
            target_vps = vps_data[self.owner_id][self.actual_idx]
            target_vps["os_version"] = os_version
            target_vps["status"] = "running"
            target_vps["suspended"] = False
            target_vps["created_at"] = datetime.now().isoformat()
            target_vps["root_password"] = root_password
            target_vps["pinggy_address"] = pinggy_address
            config_str = f"{self.ram_gb}GB RAM / {self.cpu} CPU / {self.storage_gb}GB Disk"
            target_vps["config"] = config_str
            save_vps_data()
            success_embed = create_success_embed("Reinstall Complete", f"VPS `{self.container_name}` has been successfully reinstalled!")
            add_field(success_embed, "Resources", f"**RAM:** {self.ram_gb}GB\n**CPU:** {self.cpu} Cores\n**Storage:** {self.storage_gb}GB", False)
            add_field(success_embed, "OS", os_version, True)
            add_field(success_embed, "Features", "Nesting, Privileged, FUSE, Kernel Modules (Docker Ready), Unprivileged Ports from 0", False)
            add_field(success_embed, "Disk Note", "Run `sudo resize2fs /` inside VPS if needed to expand filesystem.", False)
            await interaction.followup.send(embed=success_embed, ephemeral=True)
            try:
                owner_user = await bot.fetch_user(int(self.owner_id))
                dm_embed = create_success_embed("VPS Reinstalled!", f"Your VPS `{self.container_name}` was reinstalled with a new OS. Your SSH password has changed.")
                if pinggy_address:
                    tunnel_host, tunnel_port = pinggy_address.split(":")
                    add_field(dm_embed, "🔑 SSH Login", f"**Host:** `{tunnel_host}`\n**Port:** `{tunnel_port}`\n**User:** `root`\n**Password:** `{root_password}`\n\n```ssh root@{tunnel_host} -p {tunnel_port}```", False)
                else:
                    add_field(dm_embed, "🔑 Root Password", f"`{root_password}`\n⚠️ SSH tunnel setup failed — use `{PREFIX}manage` → 🔌 Reconnect Tunnel to try again.", False)
                await owner_user.send(embed=dm_embed)
            except Exception:
                pass
            self.stop()
        except Exception as e:
            error_embed = create_error_embed("Reinstall Failed", f"Error: {str(e)}")
            await interaction.followup.send(embed=error_embed, ephemeral=True)
            self.stop()

class ManageView(discord.ui.View):
    def __init__(self, user_id, vps_list, is_shared=False, owner_id=None, is_admin=False, actual_index: Optional[int] = None):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.vps_list = vps_list[:]
        self.selected_index = None
        self.is_shared = is_shared
        self.owner_id = owner_id or user_id
        self.is_admin = is_admin
        self.actual_index = actual_index
        self.indices = list(range(len(vps_list)))
        if self.is_shared and self.actual_index is None:
            raise ValueError("actual_index required for shared views")
        if len(vps_list) > 1:
            options = [
                discord.SelectOption(
                    label=f"VPS {i+1} ({v.get('config', 'Custom')})",
                    description=f"Status: {v.get('status', 'unknown')}",
                    value=str(i)
                ) for i, v in enumerate(vps_list)
            ]
            self.select = discord.ui.Select(placeholder="Select a VPS to manage", options=options)
            self.select.callback = self.select_vps
            self.add_item(self.select)
            self.initial_embed = create_embed("VPS Management", "Select a VPS from the dropdown menu below.", 0x1a1a1a)
            add_field(self.initial_embed, "Available VPS", "\n".join([f"**VPS {i+1}:** `{v['container_name']}` - Status: `{v.get('status', 'unknown').upper()}`" for i, v in enumerate(vps_list)]), False)
        else:
            self.selected_index = 0
            self.initial_embed = None
            self.add_action_buttons()

    async def get_initial_embed(self):
        if self.initial_embed is not None:
            return self.initial_embed
        self.initial_embed = await self.create_vps_embed(self.selected_index)
        return self.initial_embed

    async def create_vps_embed(self, index):
        vps = self.vps_list[index]
        node = get_node(vps['node_id'])
        node_name = node['name'] if node else "Unknown"
        status = vps.get('status', 'unknown')
        suspended = vps.get('suspended', False)
        whitelisted = vps.get('whitelisted', False)
        status_color = 0x00ff88 if status == 'running' and not suspended else 0xffaa00 if suspended else 0xff3366
        container_name = vps['container_name']
        stats = await get_container_stats(container_name)
        status_text = f"{stats['status'].upper()}"
        if suspended:
            status_text += " (SUSPENDED)"
        if whitelisted:
            status_text += " (WHITELISTED)"
        owner_text = ""
        if self.is_admin and self.owner_id != self.user_id:
            try:
                owner_user = await bot.fetch_user(int(self.owner_id))
                owner_text = f"\n**Owner:** {owner_user.mention}"
            except:
                owner_text = f"\n**Owner ID:** {self.owner_id}"
        embed = create_embed(
            f"VPS Management - VPS {index + 1}",
            f"Managing container: `{container_name}` on node {node_name}{owner_text}",
            status_color
        )
        resource_info = f"**Configuration:** {vps.get('config', 'Custom')}\n"
        resource_info += f"**Status:** `{status_text}`\n"
        resource_info += f"**RAM:** {vps['ram']}\n"
        resource_info += f"**CPU:** {vps['cpu']} Cores\n"
        resource_info += f"**Storage:** {vps['storage']}\n"
        resource_info += f"**OS:** {vps.get('os_version', 'ubuntu:22.04')}\n"
        resource_info += f"**Uptime:** {stats['uptime']}"
        add_field(embed, "📊 Allocated Resources", resource_info, False)
        if suspended:
            add_field(embed, "⚠️ Suspended", "This VPS is suspended. Contact an admin to unsuspend.", False)
        if whitelisted:
            add_field(embed, "✅ Whitelisted", "This VPS is exempt from auto-suspension.", False)
        live_stats = f"**CPU Usage:** {stats['cpu']:.1f}%\n**Memory:** {stats['ram']['used']}/{stats['ram']['total']} MB ({stats['ram']['pct']:.1f}%)\n**Disk:** {stats['disk']}"
        add_field(embed, "📈 Live Usage", live_stats, False)
        pinggy_address = vps.get('pinggy_address')
        if pinggy_address:
            tunnel_host, tunnel_port = pinggy_address.split(":")
            add_field(embed, "🔌 SSH Tunnel", f"**Host:** `{tunnel_host}`\n**Port:** `{tunnel_port}`\n```ssh root@{tunnel_host} -p {tunnel_port}```", False)
        else:
            add_field(embed, "🔌 SSH Tunnel", f"No active tunnel. Use 🔌 Reconnect Tunnel below.", False)
        add_field(embed, "🎮 Controls", "Use the buttons below to manage your VPS", False)
        return embed

    def add_action_buttons(self):
        if not self.is_shared and not self.is_admin:
            reinstall_button = discord.ui.Button(label="🔄 Reinstall", style=discord.ButtonStyle.danger)
            reinstall_button.callback = lambda inter: self.action_callback(inter, 'reinstall')
            self.add_item(reinstall_button)
        start_button = discord.ui.Button(label="▶ Start", style=discord.ButtonStyle.success)
        start_button.callback = lambda inter: self.action_callback(inter, 'start')
        stop_button = discord.ui.Button(label="⏸ Stop", style=discord.ButtonStyle.secondary)
        stop_button.callback = lambda inter: self.action_callback(inter, 'stop')
        ssh_button = discord.ui.Button(label="🔑 SSH", style=discord.ButtonStyle.primary)
        ssh_button.callback = lambda inter: self.action_callback(inter, 'tmate')
        stats_button = discord.ui.Button(label="📊 Stats", style=discord.ButtonStyle.secondary)
        stats_button.callback = lambda inter: self.action_callback(inter, 'stats')
        self.add_item(start_button)
        self.add_item(stop_button)
        self.add_item(ssh_button)
        self.add_item(stats_button)
        if not self.is_shared:
            addport_button = discord.ui.Button(label="➕ Add Port", style=discord.ButtonStyle.primary)
            addport_button.callback = lambda inter: self.action_callback(inter, 'addport')
            self.add_item(addport_button)
            changepass_button = discord.ui.Button(label="🔐 Change Password", style=discord.ButtonStyle.danger)
            changepass_button.callback = lambda inter: self.action_callback(inter, 'changepass')
            self.add_item(changepass_button)
            reconnect_button = discord.ui.Button(label="🔌 Reconnect Tunnel", style=discord.ButtonStyle.primary)
            reconnect_button.callback = lambda inter: self.action_callback(inter, 'reconnect_tunnel')
            self.add_item(reconnect_button)

    async def select_vps(self, interaction: discord.Interaction):
        if str(interaction.user.id) != self.user_id and not self.is_admin:
            await interaction.response.send_message(embed=create_error_embed("Access Denied", "This is not your VPS!"), ephemeral=True)
            return
        self.selected_index = int(self.select.values[0])
        await interaction.response.defer()
        new_embed = await self.create_vps_embed(self.selected_index)
        self.clear_items()
        self.add_action_buttons()
        await interaction.edit_original_response(embed=new_embed, view=self)

    async def action_callback(self, interaction: discord.Interaction, action: str):
        if str(interaction.user.id) != self.user_id and not self.is_admin:
            await interaction.response.send_message(embed=create_error_embed("Access Denied", "This is not your VPS!"), ephemeral=True)
            return
        if self.selected_index is None:
            await interaction.response.send_message(embed=create_error_embed("No VPS Selected", "Please select a VPS first."), ephemeral=True)
            return
        actual_idx = self.actual_index if self.is_shared else self.indices[self.selected_index]
        target_vps = vps_data[self.owner_id][actual_idx]
        suspended = target_vps.get('suspended', False)
        if suspended and not self.is_admin and action != 'stats':
            await interaction.response.send_message(embed=create_error_embed("Access Denied", "This VPS is suspended. Contact an admin to unsuspend."), ephemeral=True)
            return
        container_name = target_vps["container_name"]
        node_id = target_vps['node_id']
        if action == 'stats':
            stats = await get_container_stats(container_name, node_id)
            stats_embed = create_info_embed("📈 Live Statistics", f"Real-time stats for `{container_name}`")
            add_field(stats_embed, "Status", f"`{stats['status'].upper()}`", True)
            add_field(stats_embed, "CPU", f"{stats['cpu']:.1f}%", True)
            add_field(stats_embed, "Memory", f"{stats['ram']['used']}/{stats['ram']['total']} MB ({stats['ram']['pct']:.1f}%)", True)
            add_field(stats_embed, "Disk", stats['disk'], True)
            add_field(stats_embed, "Uptime", stats['uptime'], True)
            await interaction.response.send_message(embed=stats_embed, ephemeral=True)
            return
        if action == 'reinstall':
            if self.is_shared or self.is_admin:
                await interaction.response.send_message(embed=create_error_embed("Access Denied", "Only the VPS owner can reinstall!"), ephemeral=True)
                return
            if suspended:
                await interaction.response.send_message(embed=create_error_embed("Cannot Reinstall", "Unsuspend the VPS first."), ephemeral=True)
                return
            ram_gb = int(target_vps['ram'].replace('GB', ''))
            cpu = int(target_vps['cpu'])
            storage_gb = int(target_vps['storage'].replace('GB', ''))
            confirm_embed = create_warning_embed("Reinstall Warning",
                f"⚠️ **WARNING:** This will erase all data on VPS `{container_name}` and reinstall a fresh OS.\n\n"
                f"This action cannot be undone. Continue?")
            class ConfirmView(discord.ui.View):
                def __init__(self, parent_view, container_name, owner_id, actual_idx, ram_gb, cpu, storage_gb, node_id):
                    super().__init__(timeout=60)
                    self.parent_view = parent_view
                    self.container_name = container_name
                    self.owner_id = owner_id
                    self.actual_idx = actual_idx
                    self.ram_gb = ram_gb
                    self.cpu = cpu
                    self.storage_gb = storage_gb
                    self.node_id = node_id

                @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
                async def confirm(self, inter: discord.Interaction, item: discord.ui.Button):
                    await inter.response.defer(ephemeral=True)
                    try:
                        await inter.followup.send(embed=create_info_embed("Deleting Container", f"Forcefully removing container `{self.container_name}`..."), ephemeral=True)
                        await execute_lxc(self.container_name, f"delete {self.container_name} --force", node_id=self.node_id)
                        os_view = ReinstallOSSelectView(self.parent_view, self.container_name, self.owner_id, self.actual_idx, self.ram_gb, self.cpu, self.storage_gb, self.node_id)
                        await inter.followup.send(embed=create_info_embed("Select OS", "Choose the new OS for reinstallation."), view=os_view, ephemeral=True)
                    except Exception as e:
                        await inter.followup.send(embed=create_error_embed("Delete Failed", f"Error: {str(e)}"), ephemeral=True)

                @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
                async def cancel(self, inter: discord.Interaction, item: discord.ui.Button):
                    new_embed = await self.parent_view.create_vps_embed(self.parent_view.selected_index)
                    await inter.response.edit_message(embed=new_embed, view=self.parent_view)

            await interaction.response.send_message(embed=confirm_embed, view=ConfirmView(self, container_name, self.owner_id, actual_idx, ram_gb, cpu, storage_gb, node_id), ephemeral=True)
            return
        if action == 'addport':
            owner_id = self.owner_id

            class AddPortModal(discord.ui.Modal, title="Add Port Forward"):
                vps_port_input = discord.ui.TextInput(label="VPS Port (1-65535)", placeholder="e.g. 8080", max_length=5)

                async def on_submit(self, modal_inter: discord.Interaction):
                    await modal_inter.response.defer(ephemeral=True)
                    try:
                        vps_port = int(self.vps_port_input.value)
                        if vps_port < 1 or vps_port > 65535:
                            raise ValueError
                    except ValueError:
                        await modal_inter.followup.send(embed=create_error_embed("Invalid Port", "Port must be a number between 1 and 65535."), ephemeral=True)
                        return
                    allocated = get_user_allocation(owner_id)
                    used = get_user_used_ports(owner_id)
                    if used >= allocated:
                        await modal_inter.followup.send(embed=create_error_embed("Quota Exceeded", f"No available port slots. Allocated: {allocated}, Used: {used}. Contact an admin for more."), ephemeral=True)
                        return
                    host_port = await create_port_forward(owner_id, container_name, vps_port, node_id)
                    if host_port:
                        public_ip = get_public_ip()
                        success_embed = create_success_embed("Port Forward Created", f"VPS port `{vps_port}` forwarded to host port `{host_port}` (TCP & UDP).")
                        add_field(success_embed, "Access", f"`{public_ip}:{host_port}` → VPS:{vps_port}", False)
                        await modal_inter.followup.send(embed=success_embed, ephemeral=True)
                        try:
                            dm_user = await bot.fetch_user(int(owner_id))
                            dm_embed = create_success_embed("🔌 Port Forward Created", f"A new port forward was created for your VPS `{container_name}`.")
                            add_field(dm_embed, "Details", f"**VPS Port:** {vps_port}\n**External Port:** {host_port}\n**Access:** `{public_ip}:{host_port}` (TCP & UDP)", False)
                            await dm_user.send(embed=dm_embed)
                        except discord.Forbidden:
                            pass
                    else:
                        await modal_inter.followup.send(embed=create_error_embed("Failed", "Could not assign a host port. Try again later."), ephemeral=True)

            await interaction.response.send_modal(AddPortModal())
            return
        await interaction.response.defer(ephemeral=True)
        suspended = target_vps.get('suspended', False)
        if suspended:
            target_vps['suspended'] = False
            save_vps_data()
        if action == 'start':
            try:
                await safe_start_container(container_name, node_id)
                target_vps["status"] = "running"
                save_vps_data()
                await apply_internal_permissions(container_name, node_id)
                readded = await recreate_port_forwards(container_name)
                await interaction.followup.send(embed=create_success_embed("VPS Started", f"VPS `{container_name}` is now running! Re-added {readded} port forwards."), ephemeral=True)
            except Exception as e:
                await interaction.followup.send(embed=create_error_embed("Start Failed", str(e)), ephemeral=True)
        elif action == 'stop':
            try:
                await execute_lxc(container_name, f"stop {container_name}", timeout=120, node_id=node_id)
                target_vps["status"] = "stopped"
                save_vps_data()
                await interaction.followup.send(embed=create_success_embed("VPS Stopped", f"VPS `{container_name}` has been stopped!"), ephemeral=True)
            except Exception as e:
                await interaction.followup.send(embed=create_error_embed("Stop Failed", str(e)), ephemeral=True)
        elif action == 'tmate':
            if suspended:
                await interaction.followup.send(embed=create_error_embed("Access Denied", "Cannot access suspended VPS."), ephemeral=True)
                return
            await interaction.followup.send(embed=create_info_embed("SSH Access", "Generating SSH connection..."), ephemeral=True)
            try:
                # Check if tmate is installed
                try:
                    await execute_lxc(container_name, f"exec {container_name} -- which tmate", node_id=node_id)
                except:
                    await interaction.followup.send(embed=create_info_embed("Installing SSH", "Installing tmate..."), ephemeral=True)
                    await execute_lxc(container_name, f"exec {container_name} -- apt-get update -y", node_id=node_id)
                    await execute_lxc(container_name, f"exec {container_name} -- apt-get install tmate -y", node_id=node_id)
                    await interaction.followup.send(embed=create_success_embed("Installed", "SSH service installed!"), ephemeral=True)
                session_name = f"{BOT_NAME.lower()}-session-{datetime.now().strftime('%Y%m%d%H%M%S')}"
                await execute_lxc(container_name, f"exec {container_name} -- tmate -S /tmp/{session_name}.sock new-session -d", node_id=node_id)
                await asyncio.sleep(3)
                ssh_output = await execute_lxc(container_name, f"exec {container_name} -- tmate -S /tmp/{session_name}.sock display -p '#{{tmate_ssh}}'", node_id=node_id)
                ssh_url = ssh_output.strip()
                if ssh_url:
                    try:
                        ssh_embed = create_embed("🔑 SSH Access", f"SSH connection for VPS `{container_name}`:", 0x00ff88)
                        add_field(ssh_embed, "Command", f"```{ssh_url}```", False)
                        add_field(ssh_embed, "⚠️ Security", "This link is temporary. Do not share it.", False)
                        add_field(ssh_embed, "📝 Session", f"Session ID: {session_name}", False)
                        await interaction.user.send(embed=ssh_embed)
                        await interaction.followup.send(embed=create_success_embed("SSH Sent", f"Check your DMs for SSH link! Session: {session_name}"), ephemeral=True)
                    except discord.Forbidden:
                        await interaction.followup.send(embed=create_error_embed("DM Failed", "Enable DMs to receive SSH link!"), ephemeral=True)
                else:
                    await interaction.followup.send(embed=create_error_embed("SSH Failed", "No SSH URL generated."), ephemeral=True)
            except Exception as e:
                await interaction.followup.send(embed=create_error_embed("SSH Error", str(e)), ephemeral=True)
        elif action == 'changepass':
            try:
                new_password = generate_password()
                await execute_lxc(container_name, f"exec {container_name} -- bash -c \"echo 'root:{new_password}' | chpasswd\"", node_id=node_id, timeout=60)
                target_vps['root_password'] = new_password
                save_vps_data()
                try:
                    dm_user = await bot.fetch_user(int(self.owner_id))
                    dm_embed = create_success_embed("🔐 Root Password Changed", f"Your root password for VPS `{container_name}` has been changed.")
                    add_field(dm_embed, "New Password", f"`{new_password}`", False)
                    add_field(dm_embed, "⚠️ Security", "Keep this password private. Do not share it.", False)
                    await dm_user.send(embed=dm_embed)
                    await interaction.followup.send(embed=create_success_embed("Password Changed", "Check your DMs for the new password!"), ephemeral=True)
                except discord.Forbidden:
                    await interaction.followup.send(embed=create_success_embed("Password Changed", f"New password: `{new_password}`\n(Enable DMs to receive future passwords privately)"), ephemeral=True)
            except Exception as e:
                await interaction.followup.send(embed=create_error_embed("Password Change Failed", str(e)), ephemeral=True)
        elif action == 'reconnect_tunnel':
            try:
                await interaction.followup.send(embed=create_info_embed("Reconnecting", "Setting up a fresh SSH tunnel, this can take up to 30 seconds..."), ephemeral=True)
                new_address = await establish_pinggy_tunnel(container_name, node_id)
                target_vps['pinggy_address'] = new_address
                save_vps_data()
                if new_address:
                    tunnel_host, tunnel_port = new_address.split(":")
                    try:
                        dm_user = await bot.fetch_user(int(self.owner_id))
                        dm_embed = create_success_embed("🔌 SSH Tunnel Reconnected", f"A fresh SSH tunnel for VPS `{container_name}` is ready.")
                        add_field(dm_embed, "🔑 SSH Login", f"**Host:** `{tunnel_host}`\n**Port:** `{tunnel_port}`\n**User:** `root`\n\n```ssh root@{tunnel_host} -p {tunnel_port}```", False)
                        await dm_user.send(embed=dm_embed)
                        await interaction.followup.send(embed=create_success_embed("Tunnel Reconnected", "Check your DMs for the new address!"), ephemeral=True)
                    except discord.Forbidden:
                        await interaction.followup.send(embed=create_success_embed("Tunnel Reconnected", f"**Host:** `{tunnel_host}`\n**Port:** `{tunnel_port}`\n(Enable DMs to receive future addresses privately)"), ephemeral=True)
                else:
                    await interaction.followup.send(embed=create_error_embed("Reconnect Failed", "Could not establish a tunnel. Make sure the VPS is running and try again."), ephemeral=True)
            except Exception as e:
                await interaction.followup.send(embed=create_error_embed("Reconnect Failed", str(e)), ephemeral=True)
        new_embed = await self.create_vps_embed(self.selected_index)
        await interaction.edit_original_response(embed=new_embed, view=self)

@bot.command(name='manage')
async def manage_vps(ctx, user: discord.Member = None):
    if user:
        if str(ctx.author.id) not in main_admin_ids and str(ctx.author.id) not in admin_data.get("admins", []):
            await ctx.send(embed=create_error_embed("Access Denied", "Only admins can manage other users' VPS."))
            return
        user_id = str(user.id)
        vps_list = vps_data.get(user_id, [])
        if not vps_list:
            await ctx.send(embed=create_error_embed("No VPS Found", f"{user.mention} doesn't have any {BOT_NAME} VPS."))
            return
        view = ManageView(str(ctx.author.id), vps_list, is_admin=True, owner_id=user_id)
        await ctx.send(embed=create_info_embed(f"Managing {user.name}'s VPS", f"Managing VPS for {user.mention}"), view=view)
    else:
        user_id = str(ctx.author.id)
        vps_list = vps_data.get(user_id, [])
        if not vps_list:
            embed = create_error_embed("No VPS Found", f"You don't have any {BOT_NAME} VPS. Contact an admin to create one.")
            add_field(embed, "Quick Actions", f"• `{PREFIX}manage` - Manage VPS\n• Contact admin for VPS creation", False)
            await ctx.send(embed=embed)
            return
        view = ManageView(user_id, vps_list)
        embed = await view.get_initial_embed()
        await ctx.send(embed=embed, view=view)

async def get_node_status(node_id: int) -> str:
    node = get_node(node_id)
    if not node:
        return "❓ Unknown"
    if node['is_local']:
        return "🟢 Online (Local)"
    try:
        response = requests.get(f"{node['url']}/api/ping", params={'api_key': node['api_key']}, timeout=5)
        if response.status_code == 200:
            return "🟢 Online"
        else:
            return "🔴 Offline"
    except Exception as e:
        logger.error(f"Failed to ping node {node['name']}: {e}")
        return "🔴 Offline"


def get_host_disk_usage():
    try:
        result = subprocess.run(['df', '-h', '/'], capture_output=True, text=True)
        lines = result.stdout.splitlines()
        if len(lines) > 1:
            parts = lines[1].split()
            total = parts[1]
            used = parts[2]
            perc = parts[4]
            return f"{used}/{total} ({perc})"
        return "Unknown"
    except Exception as e:
        logger.error(f"Error getting disk usage: {e}")
        return "Unknown"


async def get_host_stats(node_id: int) -> Dict:
    node = get_node(node_id)
    if node['is_local']:
        return {
            "cpu": get_host_cpu_usage(),
            "ram": get_host_ram_usage(),
            "disk": get_host_disk_usage()
        }
    else:
        url = f"{node['url']}/api/get_host_stats"
        params = {"api_key": node["api_key"]}
        try:
            response = requests.get(url, params=params, timeout=10)
            response.raise_for_status()
            stats = response.json()
            # Fallbacks if remote API doesn't provide
            stats['disk'] = stats.get('disk', 'Unknown')
            return stats
        except Exception as e:
            logger.error(f"Failed to get host stats from node {node['name']}: {e}")
            return {"cpu": 0.0, "ram": 0.0, "disk": "Unknown"}


@bot.command(name='vps-list')
@is_admin()
async def vps_list(ctx, node_id: int = 1):
    node = get_node(node_id)
    if not node:
        await ctx.send(embed=create_error_embed("Node Not Found", f"Node ID {node_id} not found."))
        return

    # Get node status
    status = await get_node_status(node_id)
    is_online = status.startswith("🟢")

    # Get node resource stats (will use defaults if offline)
    stats = await get_host_stats(node_id)
    cpu_usage = stats.get('cpu', 0.0)
    ram_usage = stats.get('ram', 0.0)
    disk_usage = stats.get('disk', 'Unknown')

    # Resources field text (modern: compact inline stats with progress-like emojis)
    if is_online:
        resources_text = (
            f"**CPU** {cpu_usage:.0f}% {'█' * int(cpu_usage / 5) + '░' * (20 - int(cpu_usage / 5))} "
            f"\n**RAM** {ram_usage:.0f}% {'█' * int(ram_usage / 5) + '░' * (20 - int(ram_usage / 5))} "
            f"\n**Disk** {disk_usage}"
        )
    else:
        resources_text = "⚠️ Resources unavailable (Offline)"

    # Get VPS capacity
    current_vps = get_current_vps_count(node_id)
    total_capacity = node['total_vps']
    capacity_percent = (current_vps / total_capacity * 100) if total_capacity > 0 else 0
    capacity_text = f"{current_vps}/{total_capacity} ({capacity_percent:.0f}%)"

    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT * FROM vps WHERE node_id = ?', (node_id,))
    rows = cur.fetchall()
    conn.close()

    total_vps = len(rows)

    # Modern counters: use more intuitive emojis and clean layout
    running = 0
    stopped = 0
    suspended = 0
    other = 0
    vps_info = []
    for i, row in enumerate(rows, 1):
        vps = dict(row)
        user_id = vps['user_id']
        try:
            user = await bot.fetch_user(int(user_id))
            username = user.name
        except:
            username = f"Unknown ({user_id})"

        status = vps.get('status', 'unknown')
        suspended_flag = vps.get('suspended', False)

        # Count logic: suspended first, then status if not suspended
        if suspended_flag:
            suspended += 1
        elif status == 'running':
            running += 1
        elif status == 'stopped':
            stopped += 1
        else:
            other += 1

        # Modern emoji: vibrant and status-specific
        status_emoji = "🟢" if status == 'running' and not suspended_flag else "🟡" if suspended_flag else "🔴"
        vps_status = status.upper()
        if suspended_flag:
            vps_status += " (SUSPENDED)"
        if vps.get('whitelisted', False):
            vps_status += " (WHITELISTED)"
        config = vps.get('config', 'Custom')
        vps_info.append(f"{status_emoji} **{i}.** {username} • `{vps['container_name']}`\n _{vps_status} | {config}_")

    # Create main embed (modern: gradient-inspired colors, clean typography)
    color = 0x10b981 if is_online else 0xef4444  # Teal green / Soft red for modern feel
    embed = create_embed(
        title=f"🖥️ VPS Dashboard - {node['name']}",
        description=f"**ID:** `{node_id}` | **Region:** {node['location']}\n*Updated: <t:{int(datetime.now().timestamp())}:R>*",
        color=color
    )
    embed.set_thumbnail(url=node.get('thumbnail_url', None))

    # Inline status and capacity for compact top row
    add_field(embed, "📡 **Status**", status, True)
    add_field(embed, "🗄️ **Capacity**", capacity_text, True)

    # Resources field with modern bar visualization
    add_field(embed, "📊 **Resources**", resources_text, False)

    # Summary field (modern: compact bullet-like with inline emojis)
    summary_text = (
        f"**Total:** {total_vps} 📊\n"
        f"**Running:** {running} 🟢\n"
        f"**Stopped:** {stopped} ⏸️\n"
        f"**Suspended:** {suspended} 🟡"
    )
    if other > 0:
        summary_text += f"\n**Other:** {other} ⚠️"
    add_field(embed, "📈 **Summary**", summary_text, True)

    # VPS List - chunked embeds with modern pagination
    if vps_info:
        chunk_size = 6  # Smaller chunks for cleaner mobile-friendly embeds
        chunks = [vps_info[i:i + chunk_size] for i in range(0, len(vps_info), chunk_size)]
        first_chunk_text = "\n".join(chunks[0])
        add_field(embed, "📋 **Active VPS (1/{len(chunks)})**", f"```{first_chunk_text}```", False)

        # Paginated follow-ups with consistent styling
        for idx, chunk in enumerate(chunks[1:], 2):
            page_embed = create_embed(
                title=f"🖥️ VPS Dashboard - {node['name']} (Page {idx}/{len(chunks)})",
                description=f"**ID:** `{node_id}` | **Region:** {node['location']}\n*Updated: <t:{int(datetime.now().timestamp())}:R>*",
                color=color
            )
            chunk_text = "\n".join(chunk)
            add_field(page_embed, "📋 **VPS List**", f"```{chunk_text}```", False)
            page_embed.set_footer(text=f"Total: {total_vps} VPS | Powered by Your Bot")
            await ctx.send(embed=page_embed)
    else:
        add_field(embed, "📋 **VPS List**", "No deployments yet. Launch one! 🚀", False)

    embed.set_footer(text=f"Refresh with !vps-list {node_id} | {len(vps_info)} shown")
    await ctx.send(embed=embed)

@bot.command(name='list-all')
@is_admin()
async def list_all_vps(ctx):
    total_vps = 0
    total_users = len(vps_data)
    running_vps = 0
    stopped_vps = 0
    suspended_vps = 0
    whitelisted_vps = 0
    vps_info = []
    user_summary = []
    for user_id, vps_list in vps_data.items():
        try:
            user = await bot.fetch_user(int(user_id))
            user_vps_count = len(vps_list)
            user_running = sum(1 for vps in vps_list if vps.get('status') == 'running' and not vps.get('suspended', False))
            user_stopped = sum(1 for vps in vps_list if vps.get('status') == 'stopped')
            user_suspended = sum(1 for vps in vps_list if vps.get('suspended', False))
            user_whitelisted = sum(1 for vps in vps_list if vps.get('whitelisted', False))
            total_vps += user_vps_count
            running_vps += user_running
            stopped_vps += user_stopped
            suspended_vps += user_suspended
            whitelisted_vps += user_whitelisted
            user_summary.append(f"**{user.name}** ({user.mention}) - {user_vps_count} VPS ({user_running} running, {user_suspended} suspended, {user_whitelisted} whitelisted)")
            for i, vps in enumerate(vps_list):
                node = get_node(vps['node_id'])
                node_name = node['name'] if node else "Unknown"
                status_emoji = "🟢" if vps.get('status') == 'running' and not vps.get('suspended', False) else "🟡" if vps.get('suspended', False) else "🔴"
                status_text = vps.get('status', 'unknown').upper()
                if vps.get('suspended', False):
                    status_text += " (SUSPENDED)"
                if vps.get('whitelisted', False):
                    status_text += " (WHITELISTED)"
                vps_info.append(f"{status_emoji} **{user.name}** - VPS {i+1}: `{vps['container_name']}` - {vps.get('config', 'Custom')} - {status_text} (Node: {node_name})")
        except discord.NotFound:
            vps_info.append(f"❓ Unknown User ({user_id}) - {len(vps_list)} VPS")
    embed = create_embed("All VPS Information", "Complete overview of all VPS deployments and user statistics", 0x1a1a1a)
    add_field(embed, "System Overview", f"**Total Users:** {total_users}\n**Total VPS:** {total_vps}\n**Running:** {running_vps}\n**Stopped:** {stopped_vps}\n**Suspended:** {suspended_vps}\n**Whitelisted:** {whitelisted_vps}", False)
    await ctx.send(embed=embed)
    if user_summary:
        embed = create_embed("User Summary", f"Summary of all users and their VPS", 0x1a1a1a)
        summary_text = "\n".join(user_summary)
        chunks = [summary_text[i:i+1024] for i in range(0, len(summary_text), 1024)]
        for idx, chunk in enumerate(chunks, 1):
            add_field(embed, f"Users (Part {idx})", chunk, False)
        await ctx.send(embed=embed)
    if vps_info:
        vps_text = "\n".join(vps_info)
        chunks = [vps_text[i:i+1024] for i in range(0, len(vps_text), 1024)]
        for idx, chunk in enumerate(chunks, 1):
            embed = create_embed(f"VPS Details (Part {idx})", "List of all VPS deployments", 0x1a1a1a)
            add_field(embed, "VPS List", chunk, False)
            await ctx.send(embed=embed)

@bot.command(name='manage-shared')
async def manage_shared_vps(ctx, owner: discord.Member, vps_number: int):
    owner_id = str(owner.id)
    user_id = str(ctx.author.id)
    if owner_id not in vps_data or vps_number < 1 or vps_number > len(vps_data[owner_id]):
        await ctx.send(embed=create_error_embed("Invalid VPS", "Invalid VPS number or owner doesn't have a VPS."))
        return
    vps = vps_data[owner_id][vps_number - 1]
    if user_id not in vps.get("shared_with", []):
        await ctx.send(embed=create_error_embed("Access Denied", "You do not have access to this VPS."))
        return
    view = ManageView(user_id, [vps], is_shared=True, owner_id=owner_id, actual_index=vps_number - 1)
    embed = await view.get_initial_embed()
    await ctx.send(embed=embed, view=view)

@bot.command(name='share-user')
async def share_user(ctx, shared_user: discord.Member, vps_number: int):
    user_id = str(ctx.author.id)
    shared_user_id = str(shared_user.id)
    if user_id not in vps_data or vps_number < 1 or vps_number > len(vps_data[user_id]):
        await ctx.send(embed=create_error_embed("Invalid VPS", "Invalid VPS number or you don't have a VPS."))
        return
    vps = vps_data[user_id][vps_number - 1]
    if "shared_with" not in vps:
        vps["shared_with"] = []
    if shared_user_id in vps["shared_with"]:
        await ctx.send(embed=create_error_embed("Already Shared", f"{shared_user.mention} already has access to this VPS!"))
        return
    vps["shared_with"].append(shared_user_id)
    save_vps_data()
    await ctx.send(embed=create_success_embed("VPS Shared", f"VPS #{vps_number} shared with {shared_user.mention}!"))
    try:
        await shared_user.send(embed=create_embed("VPS Access Granted", f"You have access to VPS #{vps_number} from {ctx.author.mention}. Use `{PREFIX}manage-shared {ctx.author.mention} {vps_number}`", 0x00ff88))
    except discord.Forbidden:
        await ctx.send(embed=create_info_embed("Notification Failed", f"Could not DM {shared_user.mention}"))

@bot.command(name='share-ruser')
async def revoke_share(ctx, shared_user: discord.Member, vps_number: int):
    user_id = str(ctx.author.id)
    shared_user_id = str(shared_user.id)
    if user_id not in vps_data or vps_number < 1 or vps_number > len(vps_data[user_id]):
        await ctx.send(embed=create_error_embed("Invalid VPS", "Invalid VPS number or you don't have a VPS."))
        return
    vps = vps_data[user_id][vps_number - 1]
    if "shared_with" not in vps:
        vps["shared_with"] = []
    if shared_user_id not in vps["shared_with"]:
        await ctx.send(embed=create_error_embed("Not Shared", f"{shared_user.mention} doesn't have access to this VPS!"))
        return
    vps["shared_with"].remove(shared_user_id)
    save_vps_data()
    await ctx.send(embed=create_success_embed("Access Revoked", f"Access to VPS #{vps_number} revoked from {shared_user.mention}!"))
    try:
        await shared_user.send(embed=create_embed("VPS Access Revoked", f"Your access to VPS #{vps_number} by {ctx.author.mention} has been revoked.", 0xff3366))
    except discord.Forbidden:
        await ctx.send(embed=create_info_embed("Notification Failed", f"Could not DM {shared_user.mention}"))

@bot.command(name='ports-add-user')
@is_admin()
async def ports_add_user(ctx, amount: int, user: discord.Member):
    if amount <= 0:
        await ctx.send(embed=create_error_embed("Invalid Amount", "Amount must be a positive integer."))
        return
    user_id = str(user.id)
    allocate_ports(user_id, amount)
    embed = create_success_embed("Ports Allocated", f"Allocated {amount} port slots to {user.mention}.")
    add_field(embed, "Quota", f"Total: {get_user_allocation(user_id)} slots", False)
    await ctx.send(embed=embed)
    try:
        dm_embed = create_info_embed("Port Slots Allocated", f"You have been granted {amount} additional port forwarding slots by an admin.\nUse `{PREFIX}ports list` to view your quota and active forwards.")
        await user.send(embed=dm_embed)
    except discord.Forbidden:
        await ctx.send(embed=create_info_embed("DM Failed", f"Could not notify {user.mention} via DM."))

@bot.command(name='ports-remove-user')
@is_admin()
async def ports_remove_user(ctx, amount: int, user: discord.Member):
    if amount <= 0:
        await ctx.send(embed=create_error_embed("Invalid Amount", "Amount must be a positive integer."))
        return
    user_id = str(user.id)
    current = get_user_allocation(user_id)
    if amount > current:
        amount = current
    deallocate_ports(user_id, amount)
    remaining = get_user_allocation(user_id)
    embed = create_success_embed("Ports Deallocated", f"Removed {amount} port slots from {user.mention}.")
    add_field(embed, "Remaining Quota", f"{remaining} slots", False)
    await ctx.send(embed=embed)
    try:
        dm_embed = create_warning_embed("Port Slots Reduced", f"Your port forwarding quota has been reduced by {amount} slots by an admin.\nRemaining: {remaining} slots.")
        await user.send(embed=dm_embed)
    except discord.Forbidden:
        await ctx.send(embed=create_info_embed("DM Failed", f"Could not notify {user.mention} via DM."))

@bot.command(name='ports-revoke')
@is_admin()
async def ports_revoke(ctx, forward_id: int):
    success, user_id = await remove_port_forward(forward_id, is_admin=True)
    if success and user_id:
        try:
            user = await bot.fetch_user(int(user_id))
            dm_embed = create_warning_embed("Port Forward Revoked", f"One of your port forwards (ID: {forward_id}) has been revoked by an admin.")
            await user.send(embed=dm_embed)
        except:
            pass
        await ctx.send(embed=create_success_embed("Revoked", f"Port forward ID {forward_id} revoked."))
    else:
        await ctx.send(embed=create_error_embed("Failed", "Port forward ID not found or removal failed."))

@bot.command(name='ports')
async def ports_command(ctx, subcmd: str = None, *args):
    user_id = str(ctx.author.id)
    allocated = get_user_allocation(user_id)
    used = get_user_used_ports(user_id)
    available = allocated - used
    if subcmd is None:
        embed = create_info_embed("Port Forwarding Help", f"**Your Quota:** Allocated: {allocated}, Used: {used}, Available: {available}")
        add_field(embed, "Commands", f"{PREFIX}ports add <vps_num> <port>\n{PREFIX}ports list\n{PREFIX}ports remove <id>", False)
        await ctx.send(embed=embed)
        return
    if subcmd == 'add':
        if len(args) < 2:
            await ctx.send(embed=create_error_embed("Usage", f"Usage: {PREFIX}ports add <vps_number> <vps_port>"))
            return
        try:
            vps_num = int(args[0])
            vps_port = int(args[1])
            if vps_port < 1 or vps_port > 65535:
                raise ValueError
        except ValueError:
            await ctx.send(embed=create_error_embed("Invalid Input", "VPS number and port must be positive integers (port: 1-65535)."))
            return
        vps_list = vps_data.get(user_id, [])
        if vps_num < 1 or vps_num > len(vps_list):
            await ctx.send(embed=create_error_embed("Invalid VPS", f"Invalid VPS number (1-{len(vps_list)}). Use {PREFIX}myvps to list."))
            return
        vps = vps_list[vps_num - 1]
        container = vps['container_name']
        node_id = vps['node_id']
        if used >= allocated:
            await ctx.send(embed=create_error_embed("Quota Exceeded", f"No available slots. Allocated: {allocated}, Used: {used}. Contact admin for more."))
            return
        host_port = await create_port_forward(user_id, container, vps_port, node_id)
        if host_port:
            embed = create_success_embed("Port Forward Created", f"VPS #{vps_num} port {vps_port} (TCP/UDP) forwarded to host port {host_port}.")
            add_field(embed, "Access", f"External: {get_public_ip()}:{host_port} → VPS:{vps_port} (TCP & UDP)", False)
            add_field(embed, "Quota Update", f"Used: {used + 1}/{allocated}", False)
            await ctx.send(embed=embed)
        else:
            await ctx.send(embed=create_error_embed("Failed", "Could not assign host port. Try again later."))
    elif subcmd == 'list':
        forwards = get_user_forwards(user_id)
        embed = create_info_embed("Your Port Forwards", f"**Quota:** Allocated: {allocated}, Used: {used}, Available: {available}")
        if not forwards:
            add_field(embed, "Forwards", "No active port forwards.", False)
        else:
            text = []
            for f in forwards:
                vps_num = next((i+1 for i, v in enumerate(vps_data.get(user_id, [])) if v['container_name'] == f['vps_container']), 'Unknown')
                created = datetime.fromisoformat(f['created_at']).strftime('%Y-%m-%d %H:%M')
                text.append(f"**ID {f['id']}** - VPS #{vps_num}: {f['vps_port']} (TCP/UDP) → {f['host_port']} (Created: {created})")
            add_field(embed, "Active Forwards", "\n".join(text[:10]), False)
            if len(forwards) > 10:
                add_field(embed, "Note", f"Showing 10 of {len(forwards)}. Remove unused with {PREFIX}ports remove <id>.")
        await ctx.send(embed=embed)
    elif subcmd == 'remove':
        if len(args) < 1:
            await ctx.send(embed=create_error_embed("Usage", f"Usage: {PREFIX}ports remove <forward_id>"))
            return
        try:
            fid = int(args[0])
        except ValueError:
            await ctx.send(embed=create_error_embed("Invalid ID", "Forward ID must be an integer."))
            return
        success, _ = await remove_port_forward(fid)
        if success:
            embed = create_success_embed("Removed", f"Port forward {fid} removed (TCP & UDP).")
            add_field(embed, "Quota Update", f"Used: {used - 1}/{allocated}", False)
            await ctx.send(embed=embed)
        else:
            await ctx.send(embed=create_error_embed("Not Found", "Forward ID not found. Use !ports list."))
    else:
        await ctx.send(embed=create_error_embed("Invalid Subcommand", f"Use: add <vps_num> <port>, list, remove <id>"))

@bot.command(name='delete-vps')
@is_admin()
async def delete_vps(ctx, user: discord.Member, vps_number: int, *, reason: str = "No reason"):
    user_id = str(user.id)

    if user_id not in vps_data or vps_number < 1 or vps_number > len(vps_data[user_id]):
        await ctx.send(embed=create_error_embed(
            "Invalid VPS",
            "Invalid VPS number or user doesn't have that VPS."
        ))
        return

    vps = vps_data[user_id][vps_number - 1]
    container_name = vps["container_name"]
    node_id = vps.get("node_id", 1)

    await ctx.send(embed=create_info_embed(
        "Deleting VPS",
        f"Removing VPS #{vps_number} for {user.mention}..."
    ))

    node_result = "Not checked"

    # 1️⃣ Try deleting container
    try:
        await execute_lxc(container_name, f"delete {container_name} --force", node_id=node_id)
        node_result = "Container deleted successfully."
    except Exception as e:
        err = str(e).lower()
        if any(x in err for x in ["not found", "does not exist", "no such container"]):
            node_result = "Container not found (force DB cleanup)."
        else:
            node_result = f"Container delete failed: {e}"

    # 2️⃣ DELETE FROM DATABASE (THIS IS THE FIX)
    conn = get_db()
    cur = conn.cursor()

    cur.execute("DELETE FROM vps WHERE container_name = ?", (container_name,))
    cur.execute("DELETE FROM port_forwards WHERE vps_container = ?", (container_name,))

    conn.commit()
    conn.close()

    # 3️⃣ Remove from memory
    del vps_data[user_id][vps_number - 1]
    if not vps_data[user_id]:
        del vps_data[user_id]

        # Remove VPS role if needed
        if ctx.guild:
            role = await get_or_create_vps_role(ctx.guild)
            if role and role in user.roles:
                try:
                    await user.remove_roles(role, reason="No VPS ownership")
                except discord.Forbidden:
                    logger.warning(f"Failed to remove VPS role from {user.name}")

    save_vps_data()

    # 4️⃣ Success embed
    embed = create_success_embed("🌟 TGamerz - VPS Deleted Successfully")
    add_field(embed, "Owner", user.mention, True)
    add_field(embed, "VPS Number", f"#{vps_number}", True)
    add_field(embed, "Container", container_name, False)
    add_field(embed, "Node Result", node_result, False)
    add_field(embed, "Reason", reason, False)

    await ctx.send(embed=embed)

@bot.command(name='add-resources')
@is_admin()
async def add_resources(ctx, vps_id: str, ram: int = None, cpu: int = None, disk: int = None):
    if ram is None and cpu is None and disk is None:
        await ctx.send(embed=create_error_embed("Missing Parameters", "Please specify at least one resource to add (ram, cpu, or disk)"))
        return
    found_vps = None
    user_id = None
    vps_index = None
    for uid, vps_list in vps_data.items():
        for i, vps in enumerate(vps_list):
            if vps['container_name'] == vps_id:
                found_vps = vps
                user_id = uid
                vps_index = i
                break
        if found_vps:
            break
    if not found_vps:
        await ctx.send(embed=create_error_embed("VPS Not Found", f"No VPS found with ID: `{vps_id}`"))
        return
    node_id = found_vps['node_id']
    was_running = found_vps.get('status') == 'running' and not found_vps.get('suspended', False)
    disk_changed = disk is not None
    if was_running:
        await ctx.send(embed=create_info_embed("Stopping VPS", f"Stopping VPS `{vps_id}` to apply resource changes..."))
        try:
            await execute_lxc(vps_id, "stop {vps_id}", node_id=node_id)
            found_vps['status'] = 'stopped'
            save_vps_data()
        except Exception as e:
            await ctx.send(embed=create_error_embed("Stop Failed", f"Error stopping VPS: {str(e)}"))
            return
    changes = []
    try:
        current_ram_gb = int(found_vps['ram'].replace('GB', ''))
        current_cpu = int(found_vps['cpu'])
        current_disk_gb = int(found_vps['storage'].replace('GB', ''))
        new_ram_gb = current_ram_gb
        new_cpu = current_cpu
        new_disk_gb = current_disk_gb
        if ram is not None and ram > 0:
            new_ram_gb += ram
            ram_mb = new_ram_gb * 1024
            await execute_lxc(vps_id, f"config set {vps_id} limits.memory {ram_mb}MB", node_id=node_id)
            changes.append(f"RAM: +{ram}GB (New total: {new_ram_gb}GB)")
        if cpu is not None and cpu > 0:
            new_cpu += cpu
            await execute_lxc(vps_id, f"config set {vps_id} limits.cpu {new_cpu}", node_id=node_id)
            changes.append(f"CPU: +{cpu} cores (New total: {new_cpu} cores)")
        if disk is not None and disk > 0:
            new_disk_gb += disk
            await execute_lxc(vps_id, f"config device set {vps_id} root size={new_disk_gb}GB", node_id=node_id)
            changes.append(f"Disk: +{disk}GB (New total: {new_disk_gb}GB)")
        found_vps['ram'] = f"{new_ram_gb}GB"
        found_vps['cpu'] = str(new_cpu)
        found_vps['storage'] = f"{new_disk_gb}GB"
        found_vps['config'] = f"{new_ram_gb}GB RAM / {new_cpu} CPU / {new_disk_gb}GB Disk"
        vps_data[user_id][vps_index] = found_vps
        save_vps_data()
        if was_running:
            await execute_lxc(vps_id, f"start {vps_id}", node_id=node_id)
            found_vps['status'] = 'running'
            save_vps_data()
            await apply_internal_permissions(vps_id, node_id)
            await recreate_port_forwards(vps_id)
        embed = create_success_embed("Resources Added", f"Successfully added resources to VPS `{vps_id}`")
        add_field(embed, "Changes Applied", "\n".join(changes), False)
        if disk_changed:
            add_field(embed, "Disk Note", "Run `sudo resize2fs /` inside the VPS to expand the filesystem.", False)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Resource Addition Failed", f"Error: {str(e)}"))


@bot.command(name='status')
@is_admin()
async def system_status(ctx):
    """
    Show complete system status including:
    - Bot uptime
    - Total nodes & their status
    - Running/stopped nodes count
    - Total RAM/CPU/DISK allocated vs free
    - Total VPS & users
    - Running/stopped/suspended VPS counts
    - Total admin users
    - Whitelisted VPS
    """
    
    # Start timing for response time
    start_time = time.time()
    
    # Get bot uptime
    bot_start_time = datetime.now() - datetime.fromtimestamp(start_time - bot.latency)
    bot_uptime = str(bot_start_time).split('.')[0]  # Remove microseconds
    
    # Get total nodes
    nodes = get_nodes()
    total_nodes = len(nodes)
    
    # Node status counters
    running_nodes = 0
    stopped_nodes = 0
    local_nodes = 0
    remote_nodes = 0
    
    # Node resource tracking
    total_node_cpu_allocated = 0
    total_node_ram_allocated = 0
    total_node_disk_allocated = 0
    total_node_cpu_free = 0
    total_node_ram_free = 0
    total_node_disk_free = 0
    
    # VPS counters
    total_vps = 0
    total_users = len(vps_data)
    running_vps = 0
    stopped_vps = 0
    suspended_vps = 0
    whitelisted_vps = 0
    
    # Admin counters
    total_admins = len(admin_data.get("admins", [])) + 1  # +1 for main admin
    
    # Port statistics
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT SUM(allocated_ports) FROM port_allocations")
    total_ports_allocated = cur.fetchone()[0] or 0
    cur.execute("SELECT COUNT(*) FROM port_forwards")
    total_ports_used = cur.fetchone()[0] or 0
    conn.close()
    
    # Resource counters for all VPS
    total_ram_allocated = 0
    total_cpu_allocated = 0
    total_disk_allocated = 0
    
    # Process all VPS data
    for user_id, vps_list in vps_data.items():
        total_vps += len(vps_list)
        
        for vps in vps_list:
            # Count status
            if vps.get('suspended', False):
                suspended_vps += 1
            elif vps.get('status') == 'running':
                running_vps += 1
            else:
                stopped_vps += 1
            
            # Count whitelisted
            if vps.get('whitelisted', False):
                whitelisted_vps += 1
            
            # Calculate allocated resources
            try:
                ram_gb = int(vps['ram'].replace('GB', ''))
                total_ram_allocated += ram_gb
            except:
                pass
            
            try:
                cpu_cores = int(vps['cpu'])
                total_cpu_allocated += cpu_cores
            except:
                pass
            
            try:
                disk_gb = int(vps['storage'].replace('GB', ''))
                total_disk_allocated += disk_gb
            except:
                pass
    
    # Check node status and calculate free resources
    node_statuses = []
    
    for node in nodes:
        # Determine node type
        if node['is_local']:
            local_nodes += 1
            node_type = "🖥️ Local"
        else:
            remote_nodes += 1
            node_type = "🌐 Remote"
        
        # Check node status
        if node['is_local']:
            status = "🟢 Online"
            running_nodes += 1
            
            # Get local resources (approximate)
            try:
                # Get system memory
                mem_result = subprocess.run(['free', '-m'], capture_output=True, text=True)
                mem_lines = mem_result.stdout.splitlines()
                if len(mem_lines) > 1:
                    mem = mem_lines[1].split()
                    total_ram_mb = int(mem[1])
                    used_ram_mb = int(mem[2])
                    free_ram_mb = total_ram_mb - used_ram_mb
                    total_ram_gb = total_ram_mb / 1024
                    free_ram_gb = free_ram_mb / 1024
                else:
                    total_ram_gb = 0
                    free_ram_gb = 0
                
                # Get CPU cores
                cpu_result = subprocess.run(['nproc'], capture_output=True, text=True)
                total_cpu = int(cpu_result.stdout.strip()) if cpu_result.stdout.strip() else 0
                
                # Get disk space
                disk_result = subprocess.run(['df', '-h', '/'], capture_output=True, text=True)
                disk_lines = disk_result.stdout.splitlines()
                if len(disk_lines) > 1:
                    disk_parts = disk_lines[1].split()
                    total_disk_str = disk_parts[1]
                    # Convert to GB
                    if 'T' in total_disk_str:
                        total_disk = float(total_disk_str.replace('T', '')) * 1024
                    elif 'G' in total_disk_str:
                        total_disk = float(total_disk_str.replace('G', ''))
                    elif 'M' in total_disk_str:
                        total_disk = float(total_disk_str.replace('M', '')) / 1024
                    else:
                        total_disk = 0
                else:
                    total_disk = 0
                
                # Calculate free resources (simplified - actual would need more complex logic)
                free_cpu = max(0, total_cpu - (total_cpu_allocated // total_nodes))  # Approximate
                free_disk = max(0, total_disk - (total_disk_allocated // total_nodes))  # Approximate
                
                # Update totals
                total_node_ram_allocated += total_ram_gb - free_ram_gb
                total_node_cpu_allocated += total_cpu - free_cpu
                total_node_disk_allocated += total_disk - free_disk
                total_node_ram_free += free_ram_gb
                total_node_cpu_free += free_cpu
                total_node_disk_free += free_disk
                
            except Exception as e:
                logger.error(f"Error getting local node resources: {e}")
                status = "⚠️ Unknown"
                total_node_ram_free = 0
                total_node_cpu_free = 0
                total_node_disk_free = 0
        else:
            # Check remote node status
            try:
                response = requests.get(f"{node['url']}/api/ping", params={'api_key': node['api_key']}, timeout=5)
                if response.status_code == 200:
                    status = "🟢 Online"
                    running_nodes += 1
                else:
                    status = "🔴 Offline"
                    stopped_nodes += 1
            except:
                status = "🔴 Offline"
                stopped_nodes += 1
        
        # Get current VPS count on this node
        node_vps_count = get_current_vps_count(node['id'])
        capacity = node['total_vps']
        usage_percentage = (node_vps_count / capacity * 100) if capacity > 0 else 0
        
        node_statuses.append(
            f"**{node['name']}** ({node_type})\n"
            f"📍 {node['location']} • 📊 {node_vps_count}/{capacity} VPS ({usage_percentage:.0f}%)\n"
            f"Status: {status}"
        )
    
    # Calculate response time
    response_time = (time.time() - start_time) * 1000
    
    # Create main embed
    embed = create_embed(
        title="📊 System Status Dashboard",
        description=f"**{BOT_NAME}** - Complete System Overview\n*Generated in {response_time:.0f}ms*",
        color=0x1a1a1a
    )
    
    # Bot & Uptime Section
    add_field(embed, "🤖 Bot Status", 
        f"**Uptime:** {bot_uptime}\n"
        f"**Latency:** {round(bot.latency * 1000)}ms\n"
        f"**Version:** {BOT_VERSION}\n"
        f"**Developer:** {BOT_DEVELOPER}", 
        True)
    
    # Nodes Section
    add_field(embed, "🌐 Nodes Overview",
        f"**Total Nodes:** {total_nodes}\n"
        f"**Running:** {running_nodes} 🟢\n"
        f"**Stopped:** {stopped_nodes} 🔴\n"
        f"**Local/Remote:** {local_nodes}/{remote_nodes}",
        True)
    
    # VPS & Users Section
    add_field(embed, "👥 Users & VPS",
        f"**Total Users:** {total_users}\n"
        f"**Total VPS:** {total_vps}\n"
        f"**Running:** {running_vps} 🟢\n"
        f"**Stopped:** {stopped_vps} 🔴\n"
        f"**Suspended:** {suspended_vps} 🟡\n"
        f"**Whitelisted:** {whitelisted_vps} ✅",
        True)
    
    # Resources Section - Allocated vs Free
    add_field(embed, "💾 Resource Allocation",
        f"**RAM Allocated:** {total_ram_allocated} GB\n"
        f"**RAM Free:** {total_node_ram_free:.1f} GB\n"
        f"**CPU Allocated:** {total_cpu_allocated} Cores\n"
        f"**CPU Free:** {total_node_cpu_free:.1f} Cores\n"
        f"**Disk Allocated:** {total_disk_allocated} GB\n"
        f"**Disk Free:** {total_node_disk_free:.1f} GB",
        True)
    
    # System & Admin Section
    add_field(embed, "⚙️ System Information",
        f"**Total Admins:** {total_admins}\n"
        f"**Main Admin(s):** {', '.join(f'<@{mid}>' for mid in main_admin_ids)}\n"
        f"**Ports Allocated:** {total_ports_allocated}\n"
        f"**Ports In Use:** {total_ports_used}\n"
        f"**Ports Available:** {total_ports_allocated - total_ports_used}",
        True)
    
    # Node Details Section (if any nodes exist)
    if node_statuses:
        # Split node statuses into chunks if too long
        node_text = "\n\n".join(node_statuses)
        chunks = [node_text[i:i+1024] for i in range(0, len(node_text), 1024)]
        
        for idx, chunk in enumerate(chunks, 1):
            title = "📡 Node Details" if idx == 1 else f"📡 Node Details (Part {idx})"
            add_field(embed, title, chunk, False)
    
    # System Health Indicator
    health_status = "✅ Excellent"
    health_color = 0x00ff88
    
    if running_nodes == 0:
        health_status = "🔴 Critical - No nodes running"
        health_color = 0xff3366
    elif stopped_nodes > 0:
        health_status = "🟡 Warning - Some nodes offline"
        health_color = 0xffaa00
    elif total_vps == 0:
        health_status = "ℹ️ No VPS deployed"
        health_color = 0x00ccff
    
    add_field(embed, "🏥 System Health", health_status, False)
    
    # Footer with current time
    embed.set_footer(text=f"{BOT_NAME} System Status • Updated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    icon_url=get_tgamerz_logo_url())
    
    await ctx.send(embed=embed)


@bot.command(name='status-summary')
@is_admin()
async def status_summary(ctx):
    """
    Quick summary of system status
    """
    # Get quick stats
    nodes = get_nodes()
    total_nodes = len(nodes)
    running_nodes = 0
    
    for node in nodes:
        if node['is_local']:
            running_nodes += 1
        else:
            try:
                response = requests.get(f"{node['url']}/api/ping", params={'api_key': node['api_key']}, timeout=3)
                if response.status_code == 200:
                    running_nodes += 1
            except:
                pass
    
    total_vps = sum(len(vps_list) for vps_list in vps_data.values())
    total_users = len(vps_data)
    
    # Count VPS status
    running_vps = 0
    stopped_vps = 0
    suspended_vps = 0
    
    for vps_list in vps_data.values():
        for vps in vps_list:
            if vps.get('suspended', False):
                suspended_vps += 1
            elif vps.get('status') == 'running':
                running_vps += 1
            else:
                stopped_vps += 1
    
    embed = create_success_embed(
        "📈 Quick Status Summary",
        f"**Nodes:** {running_nodes}/{total_nodes} 🟢\n"
        f"**VPS:** {total_vps} total\n"
        f"• Running: {running_vps} 🟢\n"
        f"• Stopped: {stopped_vps} 🔴\n"
        f"• Suspended: {suspended_vps} 🟡\n"
        f"**Users:** {total_users} 👥\n"
        f"**Bot Latency:** {round(bot.latency * 1000)}ms"
    )
    
    embed.set_footer(text=f"Use '{PREFIX}status' for detailed information")
    await ctx.send(embed=embed)

@bot.command(name='admin-add')
@is_main_admin()
async def admin_add(ctx, user: discord.Member):
    user_id = str(user.id)
    if user_id in main_admin_ids:
        await ctx.send(embed=create_error_embed("Already Admin", "This user is already the main admin!"))
        return
    if user_id in admin_data.get("admins", []):
        await ctx.send(embed=create_error_embed("Already Admin", f"{user.mention} is already an admin!"))
        return
    admin_data["admins"].append(user_id)
    save_admin_data()
    await ctx.send(embed=create_success_embed("Admin Added", f"{user.mention} is now an admin!"))
    try:
        await user.send(embed=create_embed("🎉 Admin Role Granted", f"You are now an admin by {ctx.author.mention}", 0x00ff88))
    except discord.Forbidden:
        await ctx.send(embed=create_info_embed("Notification Failed", f"Could not DM {user.mention}"))

@bot.command(name='admin-remove')
@is_main_admin()
async def admin_remove(ctx, user: discord.Member):
    user_id = str(user.id)
    if user_id in main_admin_ids:
        await ctx.send(embed=create_error_embed("Cannot Remove", "You cannot remove the main admin!"))
        return
    if user_id not in admin_data.get("admins", []):
        await ctx.send(embed=create_error_embed("Not Admin", f"{user.mention} is not an admin!"))
        return
    admin_data["admins"].remove(user_id)
    save_admin_data()
    await ctx.send(embed=create_success_embed("Admin Removed", f"{user.mention} is no longer an admin!"))
    try:
        await user.send(embed=create_embed("⚠️ Admin Role Revoked", f"Your admin role was removed by {ctx.author.mention}", 0xff3366))
    except discord.Forbidden:
        await ctx.send(embed=create_info_embed("Notification Failed", f"Could not DM {user.mention}"))

@bot.command(name='add-admin')
@is_main_admin()
async def add_admin_id(ctx, user_id: str):
    """Add a main admin by raw Discord user ID (works even if the user isn't in this server)."""
    if not user_id.isdigit():
        await ctx.send(embed=create_error_embed("Invalid ID", "Please provide a numeric Discord user ID."))
        return
    if user_id in main_admin_ids:
        await ctx.send(embed=create_error_embed("Already Admin", f"`{user_id}` is already a main admin!"))
        return
    main_admin_ids.add(user_id)
    save_main_admins()
    await ctx.send(embed=create_success_embed("Main Admin Added", f"`{user_id}` is now a main admin!"))
    try:
        user = await bot.fetch_user(int(user_id))
        await user.send(embed=create_embed("🎉 Main Admin Access Granted", f"You are now a main admin of {BOT_NAME}, granted by {ctx.author.mention}", 0x00ff88))
    except Exception:
        pass

@bot.command(name='rm-admin')
@is_main_admin()
async def rm_admin_id(ctx, user_id: str):
    """Remove a main admin by raw Discord user ID."""
    if user_id not in main_admin_ids:
        await ctx.send(embed=create_error_embed("Not Admin", f"`{user_id}` is not a main admin!"))
        return
    if len(main_admin_ids) <= 1:
        await ctx.send(embed=create_error_embed("Cannot Remove", "At least one main admin must remain."))
        return
    main_admin_ids.discard(user_id)
    save_main_admins()
    await ctx.send(embed=create_success_embed("Main Admin Removed", f"`{user_id}` is no longer a main admin!"))
    try:
        user = await bot.fetch_user(int(user_id))
        await user.send(embed=create_embed("⚠️ Main Admin Access Revoked", f"Your main admin role was removed by {ctx.author.mention}", 0xff3366))
    except Exception:
        pass

@bot.command(name='admin-list')
@is_main_admin()
async def admin_list(ctx):
    admins = admin_data.get("admins", [])
    embed = create_embed("👑 Admin Team", "Current administrators:", 0x1a1a1a)
    main_admin_list = []
    for main_id in main_admin_ids:
        try:
            main_user = await bot.fetch_user(int(main_id))
            main_admin_list.append(f"• {main_user.mention} (ID: {main_id})")
        except:
            main_admin_list.append(f"• Unknown User (ID: {main_id})")
    add_field(embed, "🔰 Main Admin(s)", "\n".join(main_admin_list) or "None set", False)
    if admins:
        admin_list = []
        for admin_id in admins:
            try:
                admin_user = await bot.fetch_user(int(admin_id))
                admin_list.append(f"• {admin_user.mention} (ID: {admin_id})")
            except:
                admin_list.append(f"• Unknown User (ID: {admin_id})")
        admin_text = "\n".join(admin_list)
        add_field(embed, "🛡️ Admins", admin_text, False)
    else:
        add_field(embed, "🛡️ Admins", "No additional admins", False)
    await ctx.send(embed=embed)

@bot.command(name="userinfo")
@is_admin()
async def user_info(ctx, user: discord.Member):
    user_id = str(user.id)
    vps_list = vps_data.get(user_id, [])

    # ─── Embed ─────────────────────────────────────────────────
    embed = create_embed(
        title="👤 User Dashboard",
        description=f"Statistics & resources for {user.mention}",
        color=0x1A1A1A
    )

    # ─── Row 1 : User Info ─────────────────────────────────────
    embed.add_field(
        name="👤 User",
        value=(
            f"**Name:** `{user.name}`\n"
            f"**ID:** `{user.id}`\n"
            f"**Joined:** `{user.joined_at.strftime('%Y-%m-%d') if user.joined_at else 'Unknown'}`"
        ),
        inline=True
    )

    is_admin_user = user_id in main_admin_ids or user_id in admin_data.get("admins", [])
    embed.add_field(
        name="🛡️ Admin",
        value="✅ Yes" if is_admin_user else "❌ No",
        inline=True
    )

    embed.add_field(
        name="🖥️ VPS Count",
        value=f"`{len(vps_list)}` VPS",
        inline=True
    )

    # ─── If VPS Exists ─────────────────────────────────────────
    if vps_list:
        total_ram = total_cpu = total_storage = 0
        running = suspended = whitelisted = 0

        vps_lines = []

        for i, vps in enumerate(vps_list, start=1):
            node = get_node(vps.get("node_id"))
            node_name = node["name"] if node else "Unknown"

            ram = int(vps.get("ram", "0GB").replace("GB", ""))
            storage = int(vps.get("storage", "0GB").replace("GB", ""))
            cpu = int(vps.get("cpu", 0))

            total_ram += ram
            total_storage += storage
            total_cpu += cpu

            if vps.get("suspended"):
                status = "⛔ SUSPENDED"
                suspended += 1
            elif vps.get("status") == "running":
                status = "🟢 RUNNING"
                running += 1
            else:
                status = "🔴 STOPPED"

            if vps.get("whitelisted"):
                whitelisted += 1

            vps_lines.append(
                f"**{i}.** `{vps['container_name']}`\n"
                f"{status} | `{ram}GB` RAM • `{cpu}` CPU • `{storage}GB` Disk\n"
                f"📍 Node: `{node_name}`"
            )

        # ─── Row 2 : VPS Summary ────────────────────────────────
        embed.add_field(
            name="📊 VPS Summary",
            value=(
                f"🖥️ `{len(vps_list)}` Total\n"
                f"🟢 `{running}` Running\n"
                f"⛔ `{suspended}` Suspended\n"
                f"✅ `{whitelisted}` Whitelisted"
            ),
            inline=True
        )

        embed.add_field(
            name="📈 Resources",
            value=(
                f"**RAM:** `{total_ram} GB`\n"
                f"**CPU:** `{total_cpu} Cores`\n"
                f"**Disk:** `{total_storage} GB`"
            ),
            inline=True
        )

        port_quota = get_user_allocation(user_id)
        port_used = get_user_used_ports(user_id)

        embed.add_field(
            name="🌐 Ports",
            value=f"`{port_used}/{port_quota}` Used",
            inline=True
        )

        # ─── VPS List (Split if needed) ────────────────────────
        vps_text = "\n\n".join(vps_lines)
        for i in range(0, len(vps_text), 1024):
            embed.add_field(
                name="📋 VPS List",
                value=vps_text[i:i + 1024],
                inline=False
            )

    else:
        embed.add_field(
            name="🖥️ VPS",
            value="❌ No VPS assigned",
            inline=False
        )

    embed.set_footer(text="TGamerz • User Resource Dashboard")
    embed.timestamp = ctx.message.created_at

    await ctx.send(embed=embed)

@bot.command(name="serverstats")
@is_admin()
async def server_stats(ctx):
    # ─── Counts ────────────────────────────────────────────────
    total_users = len(vps_data)
    total_admins = len(admin_data.get("admins", [])) + 1
    total_vps = sum(len(vps_list) for vps_list in vps_data.values())

    total_ram = total_cpu = total_storage = 0
    running_vps = suspended_vps = stopped_vps = 0
    whitelisted_vps = 0

    # ─── VPS Data ──────────────────────────────────────────────
    for vps_list in vps_data.values():
        for vps in vps_list:
            total_ram += int(vps.get("ram", "0GB").replace("GB", ""))
            total_storage += int(vps.get("storage", "0GB").replace("GB", ""))
            total_cpu += int(vps.get("cpu", 0))

            if vps.get("status") == "running":
                if vps.get("suspended", False):
                    suspended_vps += 1
                else:
                    running_vps += 1
            else:
                stopped_vps += 1

            if vps.get("whitelisted", False):
                whitelisted_vps += 1

    # ─── Ports ─────────────────────────────────────────────────
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT SUM(allocated_ports) FROM port_allocations")
    total_ports_allocated = cur.fetchone()[0] or 0

    cur.execute("SELECT COUNT(*) FROM port_forwards")
    total_ports_used = cur.fetchone()[0] or 0
    conn.close()

    # ─── Embed ─────────────────────────────────────────────────
    embed = create_embed(
        title="📊 Server Statistics",
        description="**Live Infrastructure Dashboard**",
        color=0x1A1A1A
    )

    # ── Row 1 ──────────────────────────────────────────────────
    embed.add_field(
        name="👥 Users",
        value=f"`{total_users}` Users\n`{total_admins}` Admins",
        inline=True
    )

    embed.add_field(
        name="🖥️ VPS",
        value=(
            f"Total: `{total_vps}`\n"
            f"🟢 `{running_vps}` Running\n"
            f"⛔ `{suspended_vps}` Suspended"
        ),
        inline=True
    )

    embed.add_field(
        name="📌 Status",
        value=(
            f"🔴 `{stopped_vps}` Stopped\n"
            f"✅ `{whitelisted_vps}` Whitelisted"
        ),
        inline=True
    )

    # ── Row 2 ──────────────────────────────────────────────────
    embed.add_field(
        name="📈 RAM",
        value=f"`{total_ram} GB`",
        inline=True
    )

    embed.add_field(
        name="⚙️ CPU",
        value=f"`{total_cpu} Cores`",
        inline=True
    )

    embed.add_field(
        name="💾 Storage",
        value=f"`{total_storage} GB`",
        inline=True
    )

    # ── Row 3 ──────────────────────────────────────────────────
    embed.add_field(
        name="🌐 Ports Allocated",
        value=f"`{total_ports_allocated}`",
        inline=True
    )

    embed.add_field(
        name="🔌 Ports In Use",
        value=f"`{total_ports_used}`",
        inline=True
    )

    embed.add_field(
        name="📊 Utilization",
        value=(
            f"`{total_ports_used}/{total_ports_allocated}`"
            if total_ports_allocated else "`N/A`"
        ),
        inline=True
    )

    embed.set_footer(text="TGamerz • Real-Time Monitoring")
    embed.timestamp = ctx.message.created_at

    await ctx.send(embed=embed)

@bot.command(name='vpsinfo')
@is_admin()
async def vps_info(ctx, container_name: str = None):
    if not container_name:
        all_vps = []
        for user_id, vps_list in vps_data.items():
            try:
                user = await bot.fetch_user(int(user_id))
                for i, vps in enumerate(vps_list):
                    node = get_node(vps['node_id'])
                    node_name = node['name'] if node else "Unknown"
                    status_text = vps.get('status', 'unknown').upper()
                    if vps.get('suspended', False):
                        status_text += " (SUSPENDED)"
                    if vps.get('whitelisted', False):
                        status_text += " (WHITELISTED)"
                    all_vps.append(f"**{user.name}** - VPS {i+1}: `{vps['container_name']}` - {status_text} (Node: {node_name})")
            except:
                pass
        vps_text = "\n".join(all_vps)
        chunks = [vps_text[i:i+1024] for i in range(0, len(vps_text), 1024)]
        for idx, chunk in enumerate(chunks, 1):
            embed = create_embed(f"🖥️ All VPS (Part {idx})", f"List of all VPS deployments", 0x1a1a1a)
            add_field(embed, "VPS List", chunk, False)
            await ctx.send(embed=embed)
    else:
        found_vps = None
        found_user = None
        for user_id, vps_list in vps_data.items():
            for vps in vps_list:
                if vps['container_name'] == container_name:
                    found_vps = vps
                    found_user = await bot.fetch_user(int(user_id))
                    break
            if found_vps:
                break
        if not found_vps:
            await ctx.send(embed=create_error_embed("VPS Not Found", f"No VPS found with container name: `{container_name}`"))
            return
        node = get_node(found_vps['node_id'])
        node_name = node['name'] if node else "Unknown"
        suspended_text = " (SUSPENDED)" if found_vps.get('suspended', False) else ""
        whitelisted_text = " (WHITELISTED)" if found_vps.get('whitelisted', False) else ""
        embed = create_embed(f"🖥️ VPS Information - {container_name}", f"Details for VPS owned by {found_user.mention}{suspended_text}{whitelisted_text} on node {node_name}", 0x1a1a1a)
        add_field(embed, "👤 Owner", f"**Name:** {found_user.name}\n**ID:** {found_user.id}", False)
        add_field(embed, "📊 Specifications", f"**RAM:** {found_vps['ram']}\n**CPU:** {found_vps['cpu']} Cores\n**Storage:** {found_vps['storage']}", False)
        add_field(embed, "📈 Status", f"**Current:** {found_vps.get('status', 'unknown').upper()}{suspended_text}{whitelisted_text}\n**Suspended:** {found_vps.get('suspended', False)}\n**Whitelisted:** {found_vps.get('whitelisted', False)}\n**Created:** {found_vps.get('created_at', 'Unknown')}", False)
        if 'config' in found_vps:
            add_field(embed, "⚙️ Configuration", f"**Config:** {found_vps['config']}", False)
        if found_vps.get('shared_with'):
            shared_users = []
            for shared_id in found_vps['shared_with']:
                try:
                    shared_user = await bot.fetch_user(int(shared_id))
                    shared_users.append(f"• {shared_user.mention}")
                except:
                    shared_users.append(f"• Unknown User ({shared_id})")
            shared_text = "\n".join(shared_users)
            add_field(embed, "🔗 Shared With", shared_text, False)
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT COUNT(*) FROM port_forwards WHERE vps_container = ?', (container_name,))
        port_count = cur.fetchone()[0]
        conn.close()
        add_field(embed, "🌐 Active Ports", f"{port_count} forwarded ports (TCP/UDP)", False)
        await ctx.send(embed=embed)

@bot.command(name='restart-vps')
@is_admin()
async def restart_vps(ctx, container_name: str):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Restarting VPS", f"Restarting VPS `{container_name}`..."))
    try:
        await execute_lxc(container_name, f"restart {container_name}", node_id=node_id)
        for user_id, vps_list in vps_data.items():
            for vps in vps_list:
                if vps['container_name'] == container_name:
                    vps['status'] = 'running'
                    save_vps_data()
                    break
        await apply_internal_permissions(container_name, node_id)
        await recreate_port_forwards(container_name)
        await ctx.send(embed=create_success_embed("VPS Restarted", f"VPS `{container_name}` has been restarted successfully!"))
    except Exception as e:
        await ctx.send(embed=create_error_embed("Restart Failed", f"Error: {str(e)}"))

@bot.command(name='exec')
@is_admin()
async def execute_command(ctx, container_name: str, *, command: str):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Executing Command", f"Running command in VPS `{container_name}`..."))
    try:
        output = await execute_lxc(container_name, f"exec {container_name} -- bash -c \"{command}\"", node_id=node_id)
        embed = create_embed(f"Command Output - {container_name}", f"Command: `{command}`", 0x1a1a1a)
        if output.strip():
            if len(output) > 1000:
                output = output[:1000] + "\n... (truncated)"
            add_field(embed, "📤 Output", f"```\n{output}\n```", False)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Execution Failed", f"Error: {str(e)}"))

@bot.command(name='stop-vps-all')
@is_admin()
async def stop_all_vps(ctx):
    embed = create_warning_embed("Stopping All VPS", "⚠️ **WARNING:** This will stop ALL running VPS on all nodes.\n\nThis action cannot be undone. Continue?")
    class ConfirmView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=60)

        @discord.ui.button(label="Stop All VPS", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction: discord.Interaction, item: discord.ui.Button):
            await interaction.response.defer()
            try:
                stopped_count = 0
                nodes = get_nodes()
                for node in nodes:
                    if node['is_local']:
                        proc = await asyncio.create_subprocess_exec(
                            "lxc", "stop", "--all", "--force",
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE
                        )
                        stdout, stderr = await proc.communicate()
                        if proc.returncode != 0:
                            logger.error(f"Failed to stop all on local node: {stderr.decode()}")
                            continue
                    else:
                        url = f"{node['url']}/api/execute"
                        data = {"command": "lxc stop --all --force"}
                        params = {"api_key": node["api_key"]}
                        response = requests.post(url, json=data, params=params)
                        if response.status_code != 200:
                            logger.error(f"Failed to stop all on node {node['name']}")
                            continue
                    for user_id, vps_list in vps_data.items():
                        for vps in vps_list:
                            if vps.get('node_id') == node['id'] and vps.get('status') == 'running':
                                vps['status'] = 'stopped'
                                vps['suspended'] = False
                                stopped_count += 1
                save_vps_data()
                embed = create_success_embed("All VPS Stopped", f"Successfully stopped {stopped_count} VPS across all nodes.")
                await interaction.followup.send(embed=embed)
            except Exception as e:
                embed = create_error_embed("Error", f"Error stopping VPS: {str(e)}")
                await interaction.followup.send(embed=embed)

        @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction: discord.Interaction, item: discord.ui.Button):
            await interaction.response.edit_message(embed=create_info_embed("Operation Cancelled", "The stop all VPS operation has been cancelled."))

    await ctx.send(embed=embed, view=ConfirmView())

@bot.command(name='cpu-monitor')
@is_admin()
async def resource_monitor_control(ctx, action: str = "status"):
    global resource_monitor_active
    if action.lower() == "status":
        status = "Active" if resource_monitor_active else "Inactive"
        embed = create_embed("Resource Monitor Status", f"Resource monitoring is currently **{status}** (logs only; no auto-stop)", 0x00ccff if resource_monitor_active else 0xffaa00)
        add_field(embed, "Thresholds", f"{CPU_THRESHOLD}% CPU / {RAM_THRESHOLD}% RAM usage", True)
        add_field(embed, "Check Interval", f"60 seconds (all nodes)", True)
        await ctx.send(embed=embed)
    elif action.lower() == "enable":
        resource_monitor_active = True
        await ctx.send(embed=create_success_embed("Resource Monitor Enabled", "Resource monitoring has been enabled."))
    elif action.lower() == "disable":
        resource_monitor_active = False
        await ctx.send(embed=create_warning_embed("Resource Monitor Disabled", "Resource monitoring has been disabled."))
    else:
        await ctx.send(embed=create_error_embed("Invalid Action", f"Use: `{PREFIX}cpu-monitor <status|enable|disable>`"))

@bot.command(name='resize-vps')
@is_admin()
async def resize_vps(ctx, container_name: str, ram: int = None, cpu: int = None, disk: int = None):
    if ram is None and cpu is None and disk is None:
        await ctx.send(embed=create_error_embed("Missing Parameters", "Please specify at least one resource to resize (ram, cpu, or disk)"))
        return
    found_vps = None
    user_id = None
    vps_index = None
    for uid, vps_list in vps_data.items():
        for i, vps in enumerate(vps_list):
            if vps['container_name'] == container_name:
                found_vps = vps
                user_id = uid
                vps_index = i
                break
        if found_vps:
            break
    if not found_vps:
        await ctx.send(embed=create_error_embed("VPS Not Found", f"No VPS found with container name: `{container_name}`"))
        return
    node_id = found_vps['node_id']
    was_running = found_vps.get('status') == 'running' and not found_vps.get('suspended', False)
    disk_changed = disk is not None
    if was_running:
        await ctx.send(embed=create_info_embed("Stopping VPS", f"Stopping VPS `{container_name}` to apply resource changes..."))
        try:
            await execute_lxc(container_name, f"stop {container_name}", node_id=node_id)
            found_vps['status'] = 'stopped'
            save_vps_data()
        except Exception as e:
            await ctx.send(embed=create_error_embed("Stop Failed", f"Error stopping VPS: {str(e)}"))
            return
    changes = []
    try:
        new_ram = int(found_vps['ram'].replace('GB', ''))
        new_cpu = int(found_vps['cpu'])
        new_disk = int(found_vps['storage'].replace('GB', ''))
        if ram is not None and ram > 0:
            new_ram = ram
            ram_mb = ram * 1024
            await execute_lxc(container_name, f"config set {container_name} limits.memory {ram_mb}MB", node_id=node_id)
            changes.append(f"RAM: {ram}GB")
        if cpu is not None and cpu > 0:
            new_cpu = cpu
            await execute_lxc(container_name, f"config set {container_name} limits.cpu {cpu}", node_id=node_id)
            changes.append(f"CPU: {cpu} cores")
        if disk is not None and disk > 0:
            new_disk = disk
            await execute_lxc(container_name, f"config device set {container_name} root size={disk}GB", node_id=node_id)
            changes.append(f"Disk: {disk}GB")
        found_vps['ram'] = f"{new_ram}GB"
        found_vps['cpu'] = str(new_cpu)
        found_vps['storage'] = f"{new_disk}GB"
        found_vps['config'] = f"{new_ram}GB RAM / {new_cpu} CPU / {new_disk}GB Disk"
        vps_data[user_id][vps_index] = found_vps
        save_vps_data()
        if was_running:
            await safe_start_container(container_name, node_id)
            found_vps['status'] = 'running'
            save_vps_data()
            await apply_internal_permissions(container_name, node_id)
            await recreate_port_forwards(container_name)
        embed = create_success_embed("VPS Resized", f"Successfully resized resources for VPS `{container_name}`")
        add_field(embed, "Changes Applied", "\n".join(changes), False)
        if disk_changed:
            add_field(embed, "Disk Note", "Run `sudo resize2fs /` inside the VPS to expand the filesystem.", False)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Resize Failed", f"Error: {str(e)}"))

@bot.command(name='clone-vps')
@is_admin()
async def clone_vps(ctx, container_name: str, new_name: str = None):
    if not new_name:
        timestamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        new_name = f"{BOT_NAME.lower()}-{container_name}-clone-{timestamp}"
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Cloning VPS", f"Cloning VPS `{container_name}` to `{new_name}`..."))
    try:
        found_vps = None
        user_id = None
        for uid, vps_list in vps_data.items():
            for vps in vps_list:
                if vps['container_name'] == container_name:
                    found_vps = vps
                    user_id = uid
                    break
            if found_vps:
                break
        if not found_vps:
            await ctx.send(embed=create_error_embed("VPS Not Found", f"No VPS found with container name: `{container_name}`"))
            return
        await execute_lxc(container_name, f"copy {container_name} {new_name}", node_id=node_id)
        await apply_lxc_config(new_name, node_id)
        await execute_lxc(new_name, f"start {new_name}", node_id=node_id)
        await apply_internal_permissions(new_name, node_id)
        await recreate_port_forwards(new_name)
        if user_id not in vps_data:
            vps_data[user_id] = []
        new_vps = found_vps.copy()
        new_vps['container_name'] = new_name
        new_vps['status'] = 'running'
        new_vps['suspended'] = False
        new_vps['whitelisted'] = False
        new_vps['suspension_history'] = []
        new_vps['created_at'] = datetime.now().isoformat()
        new_vps['shared_with'] = []
        new_vps['id'] = None
        vps_data[user_id].append(new_vps)
        save_vps_data()
        embed = create_success_embed("VPS Cloned", f"Successfully cloned VPS `{container_name}` to `{new_name}`")
        add_field(embed, "New VPS Details", f"**RAM:** {new_vps['ram']}\n**CPU:** {new_vps['cpu']} Cores\n**Storage:** {new_vps['storage']}", False)
        add_field(embed, "Features", "Nesting, Privileged, FUSE, Kernel Modules (Docker Ready), Unprivileged Ports from 0", False)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Clone Failed", f"Error: {str(e)}"))

@bot.command(name='migrate-vps')
@is_admin()
async def migrate_vps(ctx, container_name: str, target_node_id: int):
    node_id = find_node_id_for_container(container_name)
    target_node = get_node(target_node_id)
    if not target_node:
        await ctx.send(embed=create_error_embed("Invalid Node", "Target node not found."))
        return
    await ctx.send(embed=create_info_embed("Migrating VPS", f"Migrating VPS `{container_name}` to node {target_node['name']}..."))
    try:
        await execute_lxc(container_name, f"stop {container_name}", node_id=node_id)
        temp_name = f"{BOT_NAME.lower()}-{container_name}-temp-{int(time.time())}"
        await execute_lxc(container_name, f"copy {container_name} {temp_name} -s {DEFAULT_STORAGE_POOL}", node_id=target_node_id)
        await execute_lxc(container_name, f"delete {container_name} --force", node_id=node_id)
        await execute_lxc(temp_name, f"rename {temp_name} {container_name}", node_id=target_node_id)
        await apply_lxc_config(container_name, target_node_id)
        await safe_start_container(container_name, target_node_id)
        await apply_internal_permissions(container_name, target_node_id)
        await recreate_port_forwards(container_name)
        for user_id, vps_list in vps_data.items():
            for vps in vps_list:
                if vps['container_name'] == container_name:
                    vps['node_id'] = target_node_id
                    vps['status'] = 'running'
                    vps['suspended'] = False
                    save_vps_data()
                    break
        await ctx.send(embed=create_success_embed("VPS Migrated", f"Successfully migrated VPS `{container_name}` to node {target_node['name']}"))
    except Exception as e:
        await ctx.send(embed=create_error_embed("Migration Failed", f"Error: {str(e)}"))

@bot.command(name='vps-stats')
@is_admin()
async def vps_stats(ctx, container_name: str):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Gathering Statistics", f"Collecting statistics for VPS `{container_name}`..."))
    try:
        stats = await get_container_stats(container_name, node_id)
        embed = create_embed(f"📊 VPS Statistics - {container_name}", f"Resource usage statistics", 0x1a1a1a)
        add_field(embed, "📈 Status", f"**{stats['status'].upper()}**", False)
        add_field(embed, "💻 CPU Usage", f"**{stats['cpu']:.1f}%**", True)
        add_field(embed, "🧠 Memory Usage", f"**{stats['ram']['used']}/{stats['ram']['total']} MB ({stats['ram']['pct']:.1f}%)**", True)
        add_field(embed, "💾 Disk Usage", f"**{stats['disk']}**", True)
        add_field(embed, "⏱️ Uptime", f"**{stats['uptime']}**", True)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Statistics Failed", f"Error: {str(e)}"))


@bot.command(name='node-check')
@is_admin()
async def node_check(ctx, node_id: int):
    """Check node status and available storage pools"""
    node = get_node(node_id)
    if not node:
        await ctx.send(embed=create_error_embed("Node Not Found", f"Node ID {node_id} not found."))
        return
    
    embed = create_info_embed(f"Node Check - {node['name']}", 
                             f"Checking status and configuration of node {node['name']}...")
    
    # Check if node is reachable
    status = await get_node_status(node_id)
    add_field(embed, "📡 Connection Status", status, False)
    
    if status.startswith("🟢"):
        # Try to get storage pools
        try:
            pools_output = await execute_lxc("", "storage list", node_id=node_id, timeout=30)
            add_field(embed, "💾 Available Storage Pools", f"```{pools_output}```", False)
            
            # Try to get default profile
            try:
                profile_output = await execute_lxc("", "profile list", node_id=node_id, timeout=30)
                add_field(embed, "📋 Available Profiles", f"```{profile_output[:500]}...```", False)
            except Exception as e:
                add_field(embed, "📋 Profiles", f"Error: {str(e)[:200]}", False)
                
        except Exception as e:
            add_field(embed, "💾 Storage Pools", f"Error: {str(e)[:200]}", False)
        
        # Check remote API endpoint
        try:
            test_response = requests.get(f"{node['url']}/api/ping", params={'api_key': node['api_key']}, timeout=5)
            add_field(embed, "🔌 API Endpoint", f"✅ Reachable\nURL: {node['url']}", False)
        except Exception as e:
            add_field(embed, "🔌 API Endpoint", f"❌ Unreachable\nError: {str(e)[:200]}", False)
    else:
        add_field(embed, "⚠️ Status", "Node is offline or unreachable", False)
    
    await ctx.send(embed=embed)

@bot.command(name='vps-network')
@is_admin()
async def vps_network(ctx, container_name: str, action: str, value: str = None):
    node_id = find_node_id_for_container(container_name)
    if action.lower() not in ["list", "add", "remove", "limit"]:
        await ctx.send(embed=create_error_embed("Invalid Action", f"Use: `{PREFIX}vps-network <container> <list|add|remove|limit> [value]`"))
        return
    try:
        if action.lower() == "list":
            output = await execute_lxc(container_name, f"exec {container_name} -- ip addr", node_id=node_id)
            if len(output) > 1000:
                output = output[:1000] + "\n... (truncated)"
            embed = create_embed(f"🌐 Network Interfaces - {container_name}", "Network configuration", 0x1a1a1a)
            add_field(embed, "Interfaces", f"```\n{output}\n```", False)
            await ctx.send(embed=embed)
        elif action.lower() == "limit" and value:
            await execute_lxc(container_name, f"config device set {container_name} eth0 limits.egress {value}", node_id=node_id)
            await execute_lxc(container_name, f"config device set {container_name} eth0 limits.ingress {value}", node_id=node_id)
            await ctx.send(embed=create_success_embed("Network Limited", f"Set network limit to {value} for `{container_name}`"))
        elif action.lower() == "add" and value:
            await execute_lxc(container_name, f"config device add {container_name} eth1 nic nictype=bridged parent={value}", node_id=node_id)
            await ctx.send(embed=create_success_embed("Network Added", f"Added network interface to VPS `{container_name}` with bridge `{value}`"))
        elif action.lower() == "remove" and value:
            await execute_lxc(container_name, f"config device remove {container_name} {value}", node_id=node_id)
            await ctx.send(embed=create_success_embed("Network Removed", f"Removed network interface `{value}` from VPS `{container_name}`"))
        else:
            await ctx.send(embed=create_error_embed("Invalid Parameters", "Please provide valid parameters for the action"))
    except Exception as e:
        await ctx.send(embed=create_error_embed("Network Management Failed", f"Error: {str(e)}"))

@bot.command(name='vps-processes')
@is_admin()
async def vps_processes(ctx, container_name: str):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Gathering Processes", f"Listing processes in VPS `{container_name}`..."))
    try:
        output = await execute_lxc(container_name, f"exec {container_name} -- ps aux", node_id=node_id)
        if len(output) > 1000:
            output = output[:1000] + "\n... (truncated)"
        embed = create_embed(f"⚙️ Processes - {container_name}", "Running processes", 0x1a1a1a)
        add_field(embed, "Process List", f"```\n{output}\n```", False)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Process Listing Failed", f"Error: {str(e)}"))

@bot.command(name='vps-logs')
@is_admin()
async def vps_logs(ctx, container_name: str, lines: int = 50):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Gathering Logs", f"Fetching last {lines} lines from VPS `{container_name}`..."))
    try:
        output = await execute_lxc(container_name, f"exec {container_name} -- journalctl -n {lines}", node_id=node_id)
        if len(output) > 1000:
            output = output[:1000] + "\n... (truncated)"
        embed = create_embed(f"📋 Logs - {container_name}", f"Last {lines} log lines", 0x1a1a1a)
        add_field(embed, "System Logs", f"```\n{output}\n```", False)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("Log Retrieval Failed", f"Error: {str(e)}"))

@bot.command(name='vps-uptime')
@is_admin()
async def vps_uptime(ctx, container_name: str):
    node_id = find_node_id_for_container(container_name)
    uptime = await get_container_uptime(container_name, node_id)
    embed = create_info_embed("VPS Uptime", f"Uptime for `{container_name}`: {uptime}")
    await ctx.send(embed=embed)

@bot.command(name='suspend-vps')
@is_admin()
async def suspend_vps(ctx, container_name: str, *, reason: str = "Admin action"):
    node_id = find_node_id_for_container(container_name)
    found = False
    for uid, lst in vps_data.items():
        for vps in lst:
            if vps['container_name'] == container_name:
                if vps.get('status') != 'running':
                    await ctx.send(embed=create_error_embed("Cannot Suspend", "VPS must be running to suspend."))
                    return
                try:
                    await execute_lxc(container_name, f"stop {container_name}", node_id=node_id)
                    vps['status'] = 'stopped'
                    vps['suspended'] = True
                    if 'suspension_history' not in vps:
                        vps['suspension_history'] = []
                    vps['suspension_history'].append({
                        'time': datetime.now().isoformat(),
                        'reason': reason,
                        'by': f"{ctx.author.name} ({ctx.author.id})"
                    })
                    save_vps_data()
                except Exception as e:
                    await ctx.send(embed=create_error_embed("Suspend Failed", str(e)))
                    return
                try:
                    owner = await bot.fetch_user(int(uid))
                    embed = create_warning_embed("🚨 VPS Suspended", f"Your VPS `{container_name}` has been suspended by an admin.\n\n**Reason:** {reason}\n\nContact an admin to unsuspend.")
                    await owner.send(embed=embed)
                except Exception as dm_e:
                    logger.error(f"Failed to DM owner {uid}: {dm_e}")
                await ctx.send(embed=create_success_embed("VPS Suspended", f"VPS `{container_name}` suspended. Reason: {reason}"))
                found = True
                break
        if found:
            break
    if not found:
        await ctx.send(embed=create_error_embed("Not Found", f"VPS `{container_name}` not found."))

@bot.command(name='unsuspend-vps')
@is_admin()
async def unsuspend_vps(ctx, container_name: str):
    node_id = find_node_id_for_container(container_name)
    found = False
    for uid, lst in vps_data.items():
        for vps in lst:
            if vps['container_name'] == container_name:
                if not vps.get('suspended', False):
                    await ctx.send(embed=create_error_embed("Not Suspended", "VPS is not suspended."))
                    return
                try:
                    vps['suspended'] = False
                    vps['status'] = 'running'
                    await safe_start_container(container_name, node_id)
                    await apply_internal_permissions(container_name, node_id)
                    await recreate_port_forwards(container_name)
                    save_vps_data()
                    await ctx.send(embed=create_success_embed("VPS Unsuspended", f"VPS `{container_name}` unsuspended and started."))
                    found = True
                except Exception as e:
                    await ctx.send(embed=create_error_embed("Start Failed", str(e)))
                try:
                    owner = await bot.fetch_user(int(uid))
                    embed = create_success_embed("🟢 VPS Unsuspended", f"Your VPS `{container_name}` has been unsuspended by an admin.\nYou can now manage it again.")
                    await owner.send(embed=embed)
                except Exception as dm_e:
                    logger.error(f"Failed to DM owner {uid} about unsuspension: {dm_e}")
                break
        if found:
            break
    if not found:
        await ctx.send(embed=create_error_embed("Not Found", f"VPS `{container_name}` not found."))

@bot.command(name='suspension-logs')
@is_admin()
async def suspension_logs(ctx, container_name: str = None):
    if container_name:
        found = None
        for lst in vps_data.values():
            for vps in lst:
                if vps['container_name'] == container_name:
                    found = vps
                    break
            if found:
                break
        if not found:
            await ctx.send(embed=create_error_embed("Not Found", f"VPS `{container_name}` not found."))
            return
        history = found.get('suspension_history', [])
        if not history:
            await ctx.send(embed=create_info_embed("No Suspensions", f"No suspension history for `{container_name}`."))
            return
        embed = create_embed("Suspension History", f"For `{container_name}`")
        text = []
        for h in sorted(history, key=lambda x: x['time'], reverse=True)[:10]:
            t = datetime.fromisoformat(h['time']).strftime('%Y-%m-%d %H:%M:%S')
            text.append(f"**{t}** - {h['reason']} (by {h['by']})")
        add_field(embed, "History", "\n".join(text), False)
        if len(history) > 10:
            add_field(embed, "Note", "Showing last 10 entries.")
        await ctx.send(embed=embed)
    else:
        all_logs = []
        for uid, lst in vps_data.items():
            for vps in lst:
                h = vps.get('suspension_history', [])
                for event in sorted(h, key=lambda x: x['time'], reverse=True):
                    t = datetime.fromisoformat(event['time']).strftime('%Y-%m-%d %H:%M')
                    all_logs.append(f"**{t}** - VPS `{vps['container_name']}` (Owner: <@{uid}>) - {event['reason']} (by {event['by']})")
        if not all_logs:
            await ctx.send(embed=create_info_embed("No Suspensions", "No suspension events recorded."))
            return
        logs_text = "\n".join(all_logs)
        chunks = [logs_text[i:i+1024] for i in range(0, len(logs_text), 1024)]
        for idx, chunk in enumerate(chunks, 1):
            embed = create_embed(f"Suspension Logs (Part {idx})", f"Global suspension events (newest first)")
            add_field(embed, "Events", chunk, False)
            await ctx.send(embed=embed)

@bot.command(name='apply-permissions')
@is_admin()
async def apply_permissions(ctx, container_name: str):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Applying Permissions", f"Applying advanced permissions to `{container_name}`..."))
    try:
        status = await get_container_status(container_name, node_id)
        was_running = status == 'running'
        if was_running:
            await execute_lxc(container_name, f"stop {container_name}", node_id=node_id)
        await apply_lxc_config(container_name, node_id)
        await safe_start_container(container_name, node_id)
        await apply_internal_permissions(container_name, node_id)
        await recreate_port_forwards(container_name)
        for user_id, vps_list in vps_data.items():
            for vps in vps_list:
                if vps['container_name'] == container_name:
                    vps['status'] = 'running'
                    vps['suspended'] = False
                    save_vps_data()
                    break
        await ctx.send(embed=create_success_embed("Permissions Applied", f"Advanced permissions applied to VPS `{container_name}`. Docker-ready with unprivileged ports!"))
    except Exception as e:
        await ctx.send(embed=create_error_embed("Apply Failed", f"Error: {str(e)}"))

@bot.command(name='resource-check')
@is_admin()
async def resource_check(ctx):
    suspended_count = 0
    embed = create_info_embed("Resource Check", "Checking all running VPS for high resource usage...")
    msg = await ctx.send(embed=embed)
    for user_id, vps_list in vps_data.items():
        for vps in vps_list:
            if vps.get('status') == 'running' and not vps.get('suspended', False) and not vps.get('whitelisted', False):
                container = vps['container_name']
                node_id = vps['node_id']
                stats = await get_container_stats(container, node_id)
                cpu = stats['cpu']
                ram = stats['ram']['pct']
                if cpu > CPU_THRESHOLD or ram > RAM_THRESHOLD:
                    reason = f"High resource usage: CPU {cpu:.1f}%, RAM {ram:.1f}% (threshold: {CPU_THRESHOLD}% CPU / {RAM_THRESHOLD}% RAM)"
                    logger.warning(f"Suspending {container}: {reason}")
                    try:
                        await execute_lxc(container, f"stop {container}", node_id=node_id)
                        vps['status'] = 'stopped'
                        vps['suspended'] = True
                        if 'suspension_history' not in vps:
                            vps['suspension_history'] = []
                        vps['suspension_history'].append({
                            'time': datetime.now().isoformat(),
                            'reason': reason,
                            'by': 'Manual Resource Check'
                        })
                        save_vps_data()
                        try:
                            owner = await bot.fetch_user(int(user_id))
                            warn_embed = create_warning_embed("🚨 VPS Auto-Suspended", f"Your VPS `{container}` has been suspended due to high resource usage.\n\n**Reason:** {reason}\n\nContact admin to unsuspend and address the issue.")
                            await owner.send(embed=warn_embed)
                        except Exception as dm_e:
                            logger.error(f"Failed to DM owner {user_id}: {dm_e}")
                        suspended_count += 1
                    except Exception as e:
                        logger.error(f"Failed to suspend {container}: {e}")
    final_embed = create_info_embed("Resource Check Complete", f"Checked all VPS. Suspended {suspended_count} high-usage VPS.")
    await msg.edit(embed=final_embed)

@bot.command(name='whitelist-vps')
@is_admin()
async def whitelist_vps(ctx, container_name: str, action: str):
    if action.lower() not in ['add', 'remove']:
        await ctx.send(embed=create_error_embed("Invalid Action", f"Use: `{PREFIX}whitelist-vps <container> <add|remove>`"))
        return
    found = False
    for user_id, vps_list in vps_data.items():
        for vps in vps_list:
            if vps['container_name'] == container_name:
                if action.lower() == 'add':
                    vps['whitelisted'] = True
                    msg = "added to whitelist (exempt from auto-suspension)"
                else:
                    vps['whitelisted'] = False
                    msg = "removed from whitelist"
                save_vps_data()
                await ctx.send(embed=create_success_embed("Whitelist Updated", f"VPS `{container_name}` {msg}."))
                found = True
                break
        if found:
            break
    if not found:
        await ctx.send(embed=create_error_embed("Not Found", f"VPS `{container_name}` not found."))

@bot.command(name='snapshot')
@is_admin()
async def snapshot_vps(ctx, container_name: str, snap_name: str = "snap0"):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_info_embed("Creating Snapshot", f"Creating snapshot '{snap_name}' for `{container_name}`..."))
    try:
        await execute_lxc(container_name, f"snapshot {container_name} {snap_name}", node_id=node_id)
        await ctx.send(embed=create_success_embed("Snapshot Created", f"Snapshot '{snap_name}' created for VPS `{container_name}`."))
    except Exception as e:
        await ctx.send(embed=create_error_embed("Snapshot Failed", f"Error: {str(e)}"))

@bot.command(name='list-snapshots')
@is_admin()
async def list_snapshots(ctx, container_name: str):
    node_id = find_node_id_for_container(container_name)
    try:
        result = await execute_lxc(container_name, f"snapshot list {container_name}", node_id=node_id)
        embed = create_info_embed(f"Snapshots for {container_name}", result)
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(embed=create_error_embed("List Failed", f"Error: {str(e)}"))

@bot.command(name='restore-snapshot')
@is_admin()
async def restore_snapshot(ctx, container_name: str, snap_name: str):
    node_id = find_node_id_for_container(container_name)
    await ctx.send(embed=create_warning_embed("Restore Snapshot", f"Restoring snapshot '{snap_name}' for `{container_name}` will overwrite current state. Continue?"))
    class RestoreConfirm(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=60)

        @discord.ui.button(label="Confirm Restore", style=discord.ButtonStyle.danger)
        async def confirm(self, inter: discord.Interaction, item: discord.ui.Button):
            await inter.response.defer()
            try:
                await execute_lxc(container_name, f"stop {container_name}", node_id=node_id)
                await execute_lxc(container_name, f"restore {container_name} {snap_name}", node_id=node_id)
                await safe_start_container(container_name, node_id)
                await apply_internal_permissions(container_name, node_id)
                await recreate_port_forwards(container_name)
                for uid, lst in vps_data.items():
                    for vps in lst:
                        if vps['container_name'] == container_name:
                            vps['status'] = 'running'
                            vps['suspended'] = False
                            save_vps_data()
                            break
                await inter.followup.send(embed=create_success_embed("Snapshot Restored", f"Restored '{snap_name}' for VPS `{container_name}`."))
            except Exception as e:
                await inter.followup.send(embed=create_error_embed("Restore Failed", f"Error: {str(e)}"))

        @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
        async def cancel(self, inter: discord.Interaction, item: discord.ui.Button):
            await inter.response.edit_message(embed=create_info_embed("Cancelled", "Snapshot restore cancelled."))

    await ctx.send(view=RestoreConfirm())

@bot.command(name='backup-db')
@is_admin()
async def backup_db(ctx):
    backup_name = f"vps_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    try:
        shutil.copy('vps.db', backup_name)
        if os.path.exists('vps.db-wal'):
            shutil.copy('vps.db-wal', f"{backup_name}-wal")
        if os.path.exists('vps.db-shm'):
            shutil.copy('vps.db-shm', f"{backup_name}-shm")
        await ctx.send(embed=create_success_embed("DB Backup Created", f"Backup saved as `{backup_name}` (and WAL/SHM if applicable)."))
    except Exception as e:
        await ctx.send(embed=create_error_embed("Backup Failed", f"Error: {str(e)}"))

@bot.command(name='repair-ports')
@is_admin()
async def repair_ports(ctx, container_name: str):
    await ctx.send(embed=create_info_embed("Repairing Ports", f"Re-adding port forward devices for `{container_name}`..."))
    try:
        readded = await recreate_port_forwards(container_name)
        await ctx.send(embed=create_success_embed("Ports Repaired", f"Re-added {readded} port forwards for `{container_name}`."))
    except Exception as e:
        await ctx.send(embed=create_error_embed("Repair Failed", f"Error: {str(e)}"))

@bot.command(name='about')
async def about(ctx):
    total_users = len(vps_data)
    total_vps = sum(len(vps_list) for vps_list in vps_data.values())
    latency = round(bot.latency * 1000)
    main_admin = await bot.fetch_user(MAIN_ADMIN_ID)
    embed = create_info_embed(f"About {BOT_NAME}", f"Bot information and statistics")
    add_field(embed, "Bot Name", BOT_NAME, True)
    add_field(embed, "Main Owner", main_admin.mention, True)
    add_field(embed, "Developer", BOT_DEVELOPER, True)
    add_field(embed, "Ping", f"{latency}ms", True)
    add_field(embed, "Version", BOT_VERSION, True)
    add_field(embed, "Total VPS", str(total_vps), True)
    add_field(embed, "Total Users", str(total_users), True)
    await ctx.send(embed=embed)


@bot.command(name='quickhelp')
async def quick_help(ctx):
    """Show quick reference for common tasks"""
    user_id = str(ctx.author.id)
    is_admin_user = user_id in main_admin_ids or user_id in admin_data.get("admins", [])
    
    embed = create_info_embed("🚀 Quick Help Reference", 
        "Quick reference for common tasks. Use `!help` for complete command list.")
    
    # Common user tasks
    add_field(embed, "👤 For Users", 
        "• `!myvps` - List your VPS\n"
        "• `!manage` - Start/stop/manage VPS\n"
        "• `!ports` - Manage port forwarding\n"
        "• `!share-user @user 1` - Share VPS #1\n"
        "• `!about` - Bot information", False)
    
    # VPS management
    add_field(embed, "🖥️ VPS Control", 
        "• In `!manage`: Click ▶ to start VPS\n"
        "• In `!manage`: Click ⏸ to stop VPS\n"
        "• In `!manage`: Click 🔑 for SSH access\n"
        "• In `!manage`: Click 📊 for live stats\n"
        "• In `!manage`: Click 🔄 to reinstall OS", False)
    
    # Troubleshooting
    add_field(embed, "🔧 Common Issues", 
        "• Ports not working? Use `!repair-ports <container>` (admin)\n"
        "• VPS suspended? Contact admin to unsuspend\n"
        "• Need more resources? Contact admin for upgrade\n"
        "• SSH not working? Try reinstall with different OS", False)
    
    if is_admin_user:
        add_field(embed, "🛡️ Admin Quick Actions", 
            "• `!create 2 2 20 @user` - Create 2GB/2CPU/20GB VPS\n"
            "• `!userinfo @user` - Check user details\n"
            "• `!node list` - List all nodes\n"
            "• `!serverstats` - System overview\n"
            "• `!suspend-vps <container> <reason>` - Suspend VPS", False)
    
    embed.set_footer(text=f"{BOT_NAME} VPS Manager • Use !help for complete command list")
    await ctx.send(embed=embed)

@bot.command(name='help-search')
async def help_search(ctx, *, search_term: str = None):
    """Search for commands"""
    if not search_term:
        await show_help(ctx)
        return
    
    search_term = search_term.lower()
    user_id = str(ctx.author.id)
    is_admin_user = user_id in main_admin_ids or user_id in admin_data.get("admins", [])
    is_main_admin_user = user_id in main_admin_ids
    
    # Build complete command list based on permissions
    all_commands = []
    
    # User commands (always available)
    user_categories = ["user", "vps", "ports", "system", "bot"]
    for cat in user_categories:
        all_commands.extend(HelpView(ctx).command_categories[cat]["commands"])
    
    # Admin commands
    if is_admin_user:
        all_commands.extend(HelpView(ctx).command_categories["admin"]["commands"])
        all_commands.extend(HelpView(ctx).command_categories["nodes"]["commands"])
    
    # Main admin commands
    if is_main_admin_user:
        all_commands.extend(HelpView(ctx).command_categories["main_admin"]["commands"])
    
    # Search through commands
    matches = []
    for cmd, desc in all_commands:
        if (search_term in cmd.lower() or search_term in desc.lower()):
            matches.append((cmd, desc))
    
    if not matches:
        embed = create_info_embed("🔍 No Results Found",
            f"No commands found matching '{search_term}'. Try a different search term.")
        await ctx.send(embed=embed)
        return
    
    # Show results
    embed = create_info_embed(f"🔍 Search Results for '{search_term}'",
        f"Found {len(matches)} command(s) matching your search.")
    
    # Group matches by category
    results_text = "\n".join([f"**{cmd}** - {desc}" for cmd, desc in matches[:15]])
    add_field(embed, "Matching Commands", results_text, False)
    
    if len(matches) > 15:
        add_field(embed, "Note", f"Showing 15 of {len(matches)} matches. Try a more specific search.", False)
    
    embed.set_footer(text=f"{BOT_NAME} VPS Manager • Use !help for complete list")
    await ctx.send(embed=embed)    

@bot.command(name='node')
@is_admin()
async def node_cmd(ctx, sub: str, *args):
    if sub == 'create':
        await ctx.send("Enter node name:")
        def check(m):
            return m.author == ctx.author and m.channel == ctx.channel
        name = (await bot.wait_for('message', check=check)).content.strip()
        await ctx.send("Enter location:")
        location = (await bot.wait_for('message', check=check)).content.strip()
        await ctx.send("Enter total VPS capacity:")
        total_vps_str = (await bot.wait_for('message', check=check)).content.strip()
        try:
            total_vps = int(total_vps_str)
        except ValueError:
            await ctx.send(embed=create_error_embed("Invalid Input", "Total VPS must be an integer."))
            return
        await ctx.send("Enter tags (comma separated):")
        tags_str = (await bot.wait_for('message', check=check)).content.strip()
        tags = [t.strip() for t in tags_str.split(',') if t.strip()]
        tags_json = json.dumps(tags)
        await ctx.send("Enter node URL (e.g., http://ip:port) or leave blank for local:")
        url_str = (await bot.wait_for('message', check=check)).content.strip()
        url = url_str if url_str else None
        is_local = 1 if not url else 0
        api_key = None if is_local else ''.join(random.choices('abcdefghijklmnopqrstuvwxyz0123456789', k=32))
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute('INSERT INTO nodes (name, location, total_vps, tags, api_key, url, is_local) VALUES (?, ?, ?, ?, ?, ?, ?)',
                        (name, location, total_vps, tags_json, api_key, url, is_local))
            conn.commit()
            node_id = cur.lastrowid
            embed = create_success_embed("Node Created", f"ID: {node_id}\nName: {name}\nLocation: {location}\nCapacity: {total_vps}\nTags: {', '.join(tags)}")
            if not is_local:
                add_field(embed, "API Key", api_key, False)
                add_field(embed, "URL", url, False)
                add_field(embed, "Setup", f"Run `python node-agent.py --api_key={api_key} --port=PORT` on the node server.")
            await ctx.send(embed=embed)
        except sqlite3.IntegrityError:
            await ctx.send(embed=create_error_embed("Error", "Node name already exists."))
        conn.close()
    elif sub == 'list':
        nodes = get_nodes()
        embed = create_info_embed("Nodes List", "")
        for n in nodes:
            status = "Local" if n['is_local'] else "Down"
            if not n['is_local']:
                try:
                    response = requests.get(f"{n['url']}/api/ping", params={'api_key': n['api_key']}, timeout=5)
                    status = "Up" if response.status_code == 200 else "Down"
                except:
                    pass
            field = f"ID: {n['id']}\nName: {n['name']}\nLocation: {n['location']}\nCapacity: {n['total_vps']}\nTags: {', '.join(n['tags'])}\nStatus: {status}"
            if not n['is_local']:
                field += f"\nURL: {n['url']}"
            add_field(embed, f"Node {n['id']}", field, False)
        await ctx.send(embed=embed)
    elif sub == 'edit':
        if not args:
            await ctx.send(embed=create_error_embed("Usage", f"{PREFIX}node edit <id>"))
            return
        try:
            node_id = int(args[0])
        except ValueError:
            await ctx.send(embed=create_error_embed("Invalid ID", "Node ID must be an integer."))
            return
        node = get_node(node_id)
        if not node:
            await ctx.send(embed=create_error_embed("Not Found", "Node not found."))
            return
        await ctx.send(f"Editing node {node['name']}. Enter new name ( . to skip):")
        def check(m):
            return m.author == ctx.author and m.channel == ctx.channel
        new_name = (await bot.wait_for('message', check=check)).content.strip()
        if new_name != '.':
            node['name'] = new_name
        await ctx.send("New location ( . to skip):")
        new_loc = (await bot.wait_for('message', check=check)).content.strip()
        if new_loc != '.':
            node['location'] = new_loc
        await ctx.send("New total VPS capacity ( . to skip):")
        new_total = (await bot.wait_for('message', check=check)).content.strip()
        if new_total != '.':
            node['total_vps'] = int(new_total)
        await ctx.send("New tags (comma separated, . to skip):")
        new_tags = (await bot.wait_for('message', check=check)).content.strip()
        if new_tags != '.':
            node['tags'] = json.dumps([t.strip() for t in new_tags.split(',') if t.strip()])
        if not node['is_local']:
            await ctx.send("New URL ( . to skip):")
            new_url = (await bot.wait_for('message', check=check)).content.strip()
            if new_url != '.':
                node['url'] = new_url
            await ctx.send("Regenerate API key? (y/n):")
            regen = (await bot.wait_for('message', check=check)).content.strip().lower()
            if regen == 'y':
                node['api_key'] = ''.join(random.choices('abcdefghijklmnopqrstuvwxyz0123456789', k=32))
        conn = get_db()
        cur = conn.cursor()
        cur.execute('UPDATE nodes SET name=?, location=?, total_vps=?, tags=?, api_key=?, url=? WHERE id=?',
                    (node['name'], node['location'], node['total_vps'], json.dumps(node['tags']), node.get('api_key'), node.get('url'), node_id))
        conn.commit()
        conn.close()
        embed = create_success_embed("Node Updated", f"ID: {node_id}\nName: {node['name']}\nLocation: {node['location']}\nCapacity: {node['total_vps']}\nTags: {', '.join(node['tags'])}")
        if not node['is_local']:
            add_field(embed, "API Key", node['api_key'], False)
            add_field(embed, "URL", node['url'], False)
        await ctx.send(embed=embed)
    
    # NEW: Add delete subcommand
    elif sub == 'delete':
        if not args:
            await ctx.send(embed=create_error_embed("Usage", f"{PREFIX}node delete <id> [force]"))
            return
        
        try:
            node_id = int(args[0])
        except ValueError:
            await ctx.send(embed=create_error_embed("Invalid ID", "Node ID must be an integer."))
            return
        
        force = False
        if len(args) > 1 and args[1].lower() == 'force':
            force = True
        elif len(args) > 1:
            await ctx.send(embed=create_error_embed("Invalid Argument", "Optional argument must be 'force'."))
            return
        
        node = get_node(node_id)
        if not node:
            await ctx.send(embed=create_error_embed("Not Found", "Node not found."))
            return
        
        # Check if this is the local node
        if node['is_local']:
            await ctx.send(embed=create_error_embed("Cannot Delete", "Cannot delete the local node."))
            return
        
        # Check if node has any VPS assigned
        vps_count = get_current_vps_count(node_id)
        if not force and vps_count > 0:
            await ctx.send(embed=create_error_embed("Cannot Delete", 
                f"Node has {vps_count} VPS assigned. Migrate or delete them first, or use 'force' to delete all VPS and the node."))
            return
        
        # Prepare warning message
        warning_msg = f"Are you sure you want to delete node **{node['name']}** (ID: {node_id})?\n\n"
        warning_msg += f"**Location:** {node['location']}\n"
        warning_msg += f"**Tags:** {', '.join(node['tags'])}\n\n"
        if force and vps_count > 0:
            warning_msg += f"**WARNING: Force mode will delete all {vps_count} VPS on this node first!**\n\n"
        warning_msg += "This action cannot be undone!"
        
        embed = create_warning_embed("⚠️ Delete Node", warning_msg)
        
        class ConfirmDelete(discord.ui.View):
            def __init__(self, node_id, node_name, force, vps_count):
                super().__init__(timeout=60)
                self.node_id = node_id
                self.node_name = node_name
                self.force = force
                self.vps_count = vps_count
            
            @discord.ui.button(label="Delete Node", style=discord.ButtonStyle.danger)
            async def confirm(self, inter: discord.Interaction, item: discord.ui.Button):
                if str(inter.user.id) != str(ctx.author.id):
                    await inter.response.send_message(
                        embed=create_error_embed("Access Denied", "Only the command author can confirm."),
                        ephemeral=True
                    )
                    return
                
                await inter.response.defer()
                
                conn = get_db()
                cur = conn.cursor()
                
                if self.force and self.vps_count > 0:
                    # Force delete all VPS on this node
                    cur.execute('DELETE FROM vps WHERE node_id = ?', (self.node_id,))
                
                # Delete the node from database
                cur.execute('DELETE FROM nodes WHERE id = ?', (self.node_id,))
                
                conn.commit()
                conn.close()
                
                msg = f"Node **{self.node_name}** (ID: {self.node_id}) has been deleted."
                if self.force and self.vps_count > 0:
                    msg += f" All {self.vps_count} VPS on the node were also deleted."
                
                success_embed = create_success_embed("Node Deleted", msg)
                await inter.followup.send(embed=success_embed)
                self.stop()
            
            @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
            async def cancel(self, inter: discord.Interaction, item: discord.ui.Button):
                if str(inter.user.id) != str(ctx.author.id):
                    await inter.response.send_message(
                        embed=create_error_embed("Access Denied", "Only the command author can cancel."),
                        ephemeral=True
                    )
                    return
                
                await inter.response.edit_message(
                    embed=create_info_embed("Deletion Cancelled", "Node deletion was cancelled."),
                    view=None
                )
                self.stop()
        
        await ctx.send(embed=embed, view=ConfirmDelete(node_id, node['name'], force, vps_count))
    
    elif sub == 'status':
        # New: Check node status
        if not args:
            await ctx.send(embed=create_error_embed("Usage", f"{PREFIX}node status <id>"))
            return
        
        try:
            node_id = int(args[0])
        except ValueError:
            await ctx.send(embed=create_error_embed("Invalid ID", "Node ID must be an integer."))
            return
        
        node = get_node(node_id)
        if not node:
            await ctx.send(embed=create_error_embed("Not Found", "Node not found."))
            return
        
        embed = create_info_embed(f"Node Status - {node['name']}")
        
        if node['is_local']:
            status = "🟢 Local Node"
            cpu_usage = get_host_cpu_usage()
            ram_usage = get_host_ram_usage()
            add_field(embed, "Status", status, True)
            add_field(embed, "CPU Usage", f"{cpu_usage:.1f}%", True)
            add_field(embed, "RAM Usage", f"{ram_usage:.1f}%", True)
        else:
            try:
                response = requests.get(f"{node['url']}/api/ping", params={'api_key': node['api_key']}, timeout=5)
                if response.status_code == 200:
                    status = "🟢 Online"
                    try:
                        stats_response = requests.get(f"{node['url']}/api/get_host_stats", 
                                                    params={'api_key': node['api_key']}, 
                                                    timeout=5)
                        if stats_response.status_code == 200:
                            stats = stats_response.json()
                            cpu_usage = stats.get('cpu', 0.0)
                            ram_usage = stats.get('ram', 0.0)
                            add_field(embed, "CPU Usage", f"{cpu_usage:.1f}%", True)
                            add_field(embed, "RAM Usage", f"{ram_usage:.1f}%", True)
                    except:
                        cpu_usage = "Unknown"
                        ram_usage = "Unknown"
                else:
                    status = "🔴 Offline"
            except:
                status = "🔴 Offline"
            
            add_field(embed, "Status", status, True)
        
        vps_count = get_current_vps_count(node_id)
        capacity = node['total_vps']
        usage_percentage = (vps_count / capacity * 100) if capacity > 0 else 0
        
        add_field(embed, "VPS Capacity", f"{vps_count}/{capacity} ({usage_percentage:.1f}%)", True)
        add_field(embed, "Location", node['location'], True)
        add_field(embed, "Tags", ", ".join(node['tags']), True)
        
        if not node['is_local']:
            add_field(embed, "URL", node['url'], False)
        
        await ctx.send(embed=embed)
    
    else:
        # Show help for node command
        embed = create_info_embed("Node Management", 
            f"Manage multi-node infrastructure for {BOT_NAME}")

class HelpView(discord.ui.View):
    def __init__(self, ctx):
        super().__init__(timeout=300)
        self.ctx = ctx
        self.current_category = "user"
        # Command categories
        self.command_categories = {
            "user": {
                "name": "👤 User Commands",
                "commands": [
                    (f"{PREFIX}ping", "Check bot latency"),
                    (f"{PREFIX}uptime", "Show host uptime"),
                    (f"{PREFIX}myvps", "List your VPS"),
                    (f"{PREFIX}manage [@user]", "Manage your VPS or another user's VPS (Admin only)"),
                    (f"{PREFIX}share-user @user <vps_number>", "Share VPS access"),
                    (f"{PREFIX}share-ruser @user <vps_number>", "Revoke VPS access"),
                    (f"{PREFIX}manage-shared @owner <vps_number>", "Manage shared VPS")
                ]
            },
            "vps": {
                "name": "🖥️ VPS Management",
                "commands": [
                    (f"{PREFIX}myvps", "List your VPS"),
                    (f"{PREFIX}vpsinfo [container]", "VPS information"),
                    (f"{PREFIX}vps-stats <container>", "VPS stats"),
                    (f"{PREFIX}vps-uptime <container>", "VPS uptime"),
                    (f"{PREFIX}vps-processes <container>", "List processes"),
                    (f"{PREFIX}vps-logs <container> [lines]", "Show logs"),
                    (f"{PREFIX}restart-vps <container>", "Restart VPS"),
                    (f"{PREFIX}clone-vps <container> [new_name]", "Clone VPS"),
                    (f"{PREFIX}snapshot <container> [snap_name]", "Create snapshot"),
                    (f"{PREFIX}list-snapshots <container>", "List snapshots"),
                    (f"{PREFIX}restore-snapshot <container> <snap_name>", "Restore snapshot")
                ]
            },
            "ports": {
                "name": "🔌 Port Forwarding",
                "commands": [
                    (f"{PREFIX}ports [add <vps_num> <port> | list | remove <id>]", "Manage port forwards (TCP/UDP)"),
                    (f"{PREFIX}ports-add-user <amount> @user", "Allocate port slots to user (Admin only)"),
                    (f"{PREFIX}ports-remove-user <amount> @user", "Deallocate port slots from user (Admin only)"),
                    (f"{PREFIX}ports-revoke <id>", "Revoke specific port forward (Admin only)")
                ]
            },
            "system": {
                "name": "⚙️ System Commands",
                "commands": [
                    (f"{PREFIX}serverstats", "Server statistics"),
                    (f"{PREFIX}resource-check", "Check and suspend high-usage VPS (Admin only)"),
                    (f"{PREFIX}cpu-monitor <status|enable|disable>", "Resource monitor control (logging only)"),
                    (f"{PREFIX}thresholds", "View resource thresholds"),
                    (f"{PREFIX}set-threshold <cpu> <ram>", "Set resource thresholds (Admin only)"),
                    (f"{PREFIX}set-status <type> <name>", "Set bot status (Admin only)")
                ]
            },
            "nodes": {
                "name": "🌐 Node Management",
                "commands": [
                    (f"{PREFIX}node create", "Create a new node (Admin only)"),
                    (f"{PREFIX}node list", "List all nodes (Admin only)"),
                    (f"{PREFIX}node status <id>", "Check node status (Admin only)"),
                    (f"{PREFIX}node edit <id>", "Edit node details (Admin only)"),
                    (f"{PREFIX}node delete <id>", "Delete a node (Admin only)"),
                    (f"{PREFIX}node migrate <from> <to>", "Migrate VPS between nodes (Admin only)"),
                    (f"{PREFIX}lxc-list [node_id]", "List LXC containers on node (Admin only)")
                ],
                "admin_only": True
            },
            "bot": {
                "name": "🤖 Bot Control",
                "commands": [
                    (f"{PREFIX}ping", "Check bot latency"),
                    (f"{PREFIX}uptime", "Show host uptime"),
                    (f"{PREFIX}help", "Show this help menu"),
                    (f"{PREFIX}set-status <type> <name>", "Set bot status (Admin only)")
                ]
            },
            "admin": {
                "name": "🛡️ Admin Commands",
                "commands": [
                    (f"{PREFIX}lxc-list", "List all LXC containers"),
                    (f"{PREFIX}create <ram_gb> <cpu_cores> <disk_gb> @user", "Create VPS with OS selection"),
                    (f"{PREFIX}delete-vps @user <vps_number> [reason]", "Delete user's VPS"),
                    (f"{PREFIX}add-resources <container> [ram] [cpu] [disk]", "Add resources to VPS"),
                    (f"{PREFIX}resize-vps <container> [ram] [cpu] [disk]", "Resize VPS resources"),
                    (f"{PREFIX}suspend-vps <container> [reason]", "Suspend VPS"),
                    (f"{PREFIX}unsuspend-vps <container>", "Unsuspend VPS"),
                    (f"{PREFIX}suspension-logs [container]", "View suspension logs"),
                    (f"{PREFIX}whitelist-vps <container> <add|remove>", "Whitelist VPS from auto-suspend"),
                    (f"{PREFIX}userinfo @user", "User information"),
                    (f"{PREFIX}list-all", "List all VPS"),
                    (f"{PREFIX}exec <container> <command>", "Execute command"),
                    (f"{PREFIX}stop-vps-all", "Stop all VPS"),
                    (f"{PREFIX}migrate-vps <container> <pool>", "Migrate VPS"),
                    (f"{PREFIX}vps-network <container> <action> [value]", "Network management"),
                    (f"{PREFIX}apply-permissions <container>", "Apply Docker-ready permissions")
                ],
                "admin_only": True
            },
            "main_admin": {
                "name": "👑 Main Admin Commands",
                "commands": [
                    (f"{PREFIX}admin-add @user", "Add admin (mention)"),
                    (f"{PREFIX}admin-remove @user", "Remove admin (mention)"),
                    (f"{PREFIX}add-admin <user_id>", "Add main admin (by ID)"),
                    (f"{PREFIX}rm-admin <user_id>", "Remove main admin (by ID)"),
                    (f"{PREFIX}admin-list", "List admins")
                ],
                "admin_only": True,
                "main_admin_only": True
            }
        }
        self.update_select()
        self.update_embed()
        self.add_item(self.select)

    def update_select(self):
        """Update the category selection dropdown based on user permissions"""
        self.select = discord.ui.Select(placeholder="Select Category", options=[])
        user_id = str(self.ctx.author.id)
        is_admin_user = user_id in main_admin_ids or user_id in admin_data.get("admins", [])
        is_main_admin_user = user_id in main_admin_ids
       
        # Add all categories that user has access to
        options = []
        # Always show basic categories
        basic_categories = ["user", "vps", "ports", "system", "bot"]
        for category in basic_categories:
            options.append(discord.SelectOption(
                label=self.command_categories[category]["name"],
                value=category,
                emoji=self.get_category_emoji(category)
            ))
       
        # Add nodes category if admin
        if is_admin_user:
            options.append(discord.SelectOption(
                label=self.command_categories["nodes"]["name"],
                value="nodes",
                emoji=self.get_category_emoji("nodes")
            ))
       
        # Add admin categories if user has permissions
        if is_admin_user:
            options.append(discord.SelectOption(
                label=self.command_categories["admin"]["name"],
                value="admin",
                emoji=self.get_category_emoji("admin")
            ))
       
        if is_main_admin_user:
            options.append(discord.SelectOption(
                label=self.command_categories["main_admin"]["name"],
                value="main_admin",
                emoji=self.get_category_emoji("main_admin")
            ))
       
        self.select.options = options
        self.select.callback = self.select_callback
   
    async def select_callback(self, interaction: discord.Interaction):
        """Handle category selection"""
        if interaction.user != self.ctx.author:
            await interaction.response.send_message("This menu is not for you!", ephemeral=True)
            return
        
        self.current_category = interaction.data['values'][0]
        self.update_embed()
        await interaction.response.edit_message(embed=self.embed, view=self)

    def get_category_emoji(self, category):
        """Get emoji for each category"""
        emojis = {
            "user": "👤",
            "vps": "🖥️",
            "ports": "🔌",
            "system": "⚙️",
            "bot": "🤖",
            "nodes": "🌐",
            "admin": "🛡️",
            "main_admin": "👑"
        }
        return emojis.get(category, "📁")
   
    def update_embed(self):
        """Update the embed based on current category and user permissions"""
        category_data = self.command_categories[self.current_category]
        # Create embed with category-specific styling
        colors = {
            "user": 0x3498db, # Blue
            "vps": 0x2ecc71, # Green
            "ports": 0xe74c3c, # Red
            "system": 0xf39c12, # Orange
            "bot": 0x9b59b6, # Purple
            "nodes": 0x1abc9c, # Teal
            "admin": 0xe67e22, # Carrot
            "main_admin": 0xf1c40f # Yellow
        }
        color = colors.get(self.current_category, 0x1a1a1a)
       
        title = f"📚 {BOT_NAME} Command Help - {category_data['name']}"
        description = f"**{category_data['name']}**\nUse the dropdown below to switch categories."
       
        # Add helpful tips based on category
        tips = {
            "user": "Tip: Use `!myvps` to see all your VPS and `!manage` to control them.",
            "vps": "Tip: Snapshots are useful before making major changes to your VPS.",
            "ports": "Tip: Port forwards work for both TCP and UDP protocols.",
            "system": "Tip: Set thresholds to monitor resource usage across nodes.",
            "nodes": "Tip: Use `!node list` to see all available nodes and their status.",
            "admin": "Tip: Always check `!userinfo @user` before modifying VPS.",
            "main_admin": "Tip: Be careful when adding/removing admin privileges."
        }
       
        if self.current_category in tips:
            description += f"\n\n💡 {tips[self.current_category]}"
       
        self.embed = create_embed(title, description, color)
       
        # Add commands to embed
        commands_text = "\n".join([f"**{cmd}** - {desc}" for cmd, desc in category_data["commands"]])
        add_field(self.embed, "Commands", commands_text, False)
       
        # Add appropriate footer based on category
        footers = {
            "user": f"{BOT_NAME} VPS Manager • User Commands • Need help? Contact admin",
            "vps": f"{BOT_NAME} VPS Manager • VPS Management • Snapshots • Cloning",
            "ports": f"{BOT_NAME} VPS Manager • Port Forwarding • TCP/UDP Support",
            "system": f"{BOT_NAME} VPS Manager • System Monitoring • Resource Management",
            "nodes": f"{BOT_NAME} VPS Manager • Multi-Node Management • Distributed Infrastructure",
            "bot": f"{BOT_NAME} VPS Manager • Bot Control • Status Management",
            "admin": f"{BOT_NAME} VPS Manager • Admin Panel • Restricted Access",
            "main_admin": f"{BOT_NAME} VPS Manager • Main Admin • Full System Control"
        }
       
        self.embed.set_footer(text=footers.get(self.current_category, f"{BOT_NAME} VPS Manager"))


@bot.command(name='help')
async def show_help(ctx):
    """Display the interactive help menu"""
    view = HelpView(ctx)
    await ctx.send(embed=view.embed, view=view)


# Command aliases for typos and convenience
@bot.command(name='mangage')
async def manage_typo(ctx):
    await ctx.send(embed=create_info_embed("Command Correction", f"Did you mean `{PREFIX}manage`? Use the correct command."))


@bot.command(name='commands')
async def commands_alias(ctx):
    """Alias for help command"""
    await show_help(ctx)


@bot.command(name='stats')
async def stats_alias(ctx):
    if str(ctx.author.id) in main_admin_ids or str(ctx.author.id) in admin_data.get("admins", []):
        await server_stats(ctx)
    else:
        await ctx.send(embed=create_error_embed("Access Denied", "This command requires admin privileges."))


@bot.command(name='info')
async def info_alias(ctx, user: discord.Member = None):
    if str(ctx.author.id) in main_admin_ids or str(ctx.author.id) in admin_data.get("admins", []):
        if user:
            await user_info(ctx, user)
        else:
            await ctx.send(embed=create_error_embed("Usage", f"Please specify a user: `{PREFIX}info @user`"))
    else:
        await ctx.send(embed=create_error_embed("Access Denied", "This command requires admin privileges."))
# Run the bot
if __name__ == "__main__":
    if DISCORD_TOKEN:
        bot.run(DISCORD_TOKEN)
    else:
        logger.error("No Discord token found in DISCORD_TOKEN environment variable.")
