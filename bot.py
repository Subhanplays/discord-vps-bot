import discord
from discord.ext import commands, tasks
from discord import ui, app_commands
import os
import random
import string
import json
import subprocess
from dotenv import load_dotenv
import asyncio
import datetime
import docker
import time
import logging
import traceback
import aiohttp
import socket
import re
import psutil
import platform
import shutil
from typing import Optional, Literal
import sqlite3
import pickle
import base64
import threading

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('vpsbot.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger('VPSBot')

# Load environment variables
load_dotenv()

# Bot configuration
TOKEN = os.getenv('DISCORD_TOKEN')
ADMIN_IDS = {int(id_) for id_ in os.getenv('ADMIN_IDS', '1210291131301101618').split(',') if id_.strip()}
ADMIN_ROLE_ID = int(os.getenv('ADMIN_ROLE_ID', '1376177459870961694'))
WATERMARK = "CloudVPS Manager"
WELCOME_MESSAGE = "Welcome to your CloudVPS! Powered by VPSBot"
MAX_VPS_PER_USER = int(os.getenv('MAX_VPS_PER_USER', '3'))
DEFAULT_OS_IMAGE = os.getenv('DEFAULT_OS_IMAGE', 'ubuntu:22.04')
DOCKER_NETWORK = os.getenv('DOCKER_NETWORK', 'bridge')
MAX_CONTAINERS = int(os.getenv('MAX_CONTAINERS', '100'))
DB_FILE = 'vpsbot.db'
BACKUP_FILE = 'vpsbot_backup.pkl'

# Known miner process names/patterns
MINER_PATTERNS = [
    'xmrig', 'ethminer', 'cgminer', 'sgminer', 'bfgminer',
    'minerd', 'cpuminer', 'cryptonight', 'stratum', 'pool'
]

# Dockerfile template for custom images
DOCKERFILE_TEMPLATE = """
FROM {base_image}

# Prevent prompts
ENV DEBIAN_FRONTEND=noninteractive

# Install systemd, sudo, SSH, Docker and other essential packages
RUN apt-get update && \\
    apt-get install -y systemd systemd-sysv dbus sudo \\
                       curl gnupg2 apt-transport-https ca-certificates \\
                       software-properties-common \\
                       docker.io openssh-server tmate && \\
    apt-get clean && rm -rf /var/lib/apt/lists/*

# Root password
RUN echo "root:{root_password}" | chpasswd

# Create user and set password
RUN useradd -m -s /bin/bash {username} && \\
    echo "{username}:{user_password}" | chpasswd && \\
    usermod -aG sudo {username}

# Enable SSH login
RUN mkdir /var/run/sshd && \\
    sed -i 's/#PermitRootLogin prohibit-password/PermitRootLogin yes/' /etc/ssh/sshd_config && \\
    sed -i 's/#PasswordAuthentication yes/PasswordAuthentication yes/' /etc/ssh/sshd_config

# Enable services on boot
RUN systemctl enable ssh && \\
    systemctl enable docker

# CloudVPS customization
RUN echo '{welcome_message}' > /etc/motd && \\
    echo 'echo "{welcome_message}"' >> /home/{username}/.bashrc && \\
    echo '{watermark}' > /etc/machine-info && \\
    echo 'cloudvps-{vps_id}' > /etc/hostname

# Install additional useful packages
RUN apt-get update && \\
    apt-get install -y neofetch htop nano vim wget git tmux net-tools dnsutils iputils-ping && \\
    apt-get clean && \\
    rm -rf /var/lib/apt/lists/*

# Fix systemd inside container
STOPSIGNAL SIGRTMIN+3

# Boot into systemd (like a VM)
CMD ["/sbin/init"]
"""

class Database:
    """Handles all data persistence using SQLite3"""
    def __init__(self, db_file):
        try:
            # Ensure the directory exists and is writable
            db_dir = os.path.dirname(db_file)
            if db_dir and not os.path.exists(db_dir):
                os.makedirs(db_dir, exist_ok=True)
            
            self.conn = sqlite3.connect(db_file, check_same_thread=False)
            self.cursor = self.conn.cursor()
            self._create_tables()
            self._initialize_settings()
        except Exception as e:
            logger.error(f"Database setup failed: {e}")
            raise

    def _create_tables(self):
        """Create necessary tables"""
        self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS vps_instances (
                token TEXT PRIMARY KEY,
                vps_id TEXT UNIQUE,
                container_id TEXT,
                memory INTEGER,
                cpu INTEGER,
                disk INTEGER,
                username TEXT,
                password TEXT,
                root_password TEXT,
                created_by TEXT,
                created_at TEXT,
                tmate_session TEXT,
                watermark TEXT,
                os_image TEXT,
                restart_count INTEGER DEFAULT 0,
                last_restart TEXT,
                status TEXT DEFAULT 'running',
                use_custom_image BOOLEAN DEFAULT 1
            )
        ''')
        
        self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS usage_stats (
                key TEXT PRIMARY KEY,
                value INTEGER DEFAULT 0
            )
        ''')
        
        self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        ''')
        
        self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id TEXT PRIMARY KEY
            )
        ''')
        
        self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS admin_users (
                user_id TEXT PRIMARY KEY
            )
        ''')
        
        self.conn.commit()

    def _initialize_settings(self):
        """Initialize default settings"""
        defaults = {
            'max_containers': str(MAX_CONTAINERS),
            'max_vps_per_user': str(MAX_VPS_PER_USER)
        }
        for key, value in defaults.items():
            self.cursor.execute('INSERT OR IGNORE INTO system_settings (key, value) VALUES (?, ?)', (key, value))
        
        # Load admin users from database
        self.cursor.execute('SELECT user_id FROM admin_users')
        for row in self.cursor.fetchall():
            ADMIN_IDS.add(int(row[0]))
            
        self.conn.commit()

    def get_setting(self, key, default=None):
        self.cursor.execute('SELECT value FROM system_settings WHERE key = ?', (key,))
        result = self.cursor.fetchone()
        return int(result[0]) if result else default

    def set_setting(self, key, value):
        self.cursor.execute('INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, ?)', (key, str(value)))
        self.conn.commit()

    def get_stat(self, key, default=0):
        self.cursor.execute('SELECT value FROM usage_stats WHERE key = ?', (key,))
        result = self.cursor.fetchone()
        return result[0] if result else default

    def increment_stat(self, key, amount=1):
        current = self.get_stat(key)
        self.cursor.execute('INSERT OR REPLACE INTO usage_stats (key, value) VALUES (?, ?)', (key, current + amount))
        self.conn.commit()

    def get_vps_by_id(self, vps_id):
        self.cursor.execute('SELECT * FROM vps_instances WHERE vps_id = ?', (vps_id,))
        row = self.cursor.fetchone()
        if not row:
            return None, None
        columns = [desc[0] for desc in self.cursor.description]
        vps = dict(zip(columns, row))
        return vps['token'], vps

    def get_vps_by_token(self, token):
        self.cursor.execute('SELECT * FROM vps_instances WHERE token = ?', (token,))
        row = self.cursor.fetchone()
        if not row:
            return None
        columns = [desc[0] for desc in self.cursor.description]
        return dict(zip(columns, row))

    def get_user_vps_count(self, user_id):
        self.cursor.execute('SELECT COUNT(*) FROM vps_instances WHERE created_by = ?', (str(user_id),))
        return self.cursor.fetchone()[0]

    def get_user_vps(self, user_id):
        self.cursor.execute('SELECT * FROM vps_instances WHERE created_by = ?', (str(user_id),))
        columns = [desc[0] for desc in self.cursor.description]
        return [dict(zip(columns, row)) for row in self.cursor.fetchall()]

    def get_all_vps(self):
        self.cursor.execute('SELECT * FROM vps_instances')
        columns = [desc[0] for desc in self.cursor.description]
        return {row[0]: dict(zip(columns, row)) for row in self.cursor.fetchall()}

    def add_vps(self, vps_data):
        columns = ', '.join(vps_data.keys())
        placeholders = ', '.join('?' for _ in vps_data)
        self.cursor.execute(f'INSERT INTO vps_instances ({columns}) VALUES ({placeholders})', tuple(vps_data.values()))
        self.conn.commit()
        self.increment_stat('total_vps_created')

    def remove_vps(self, token):
        self.cursor.execute('DELETE FROM vps_instances WHERE token = ?', (token,))
        self.conn.commit()
        return self.cursor.rowcount > 0

    def update_vps(self, token, updates):
        set_clause = ', '.join(f'{k} = ?' for k in updates)
        values = list(updates.values()) + [token]
        self.cursor.execute(f'UPDATE vps_instances SET {set_clause} WHERE token = ?', values)
        self.conn.commit()
        return self.cursor.rowcount > 0

    def is_user_banned(self, user_id):
        self.cursor.execute('SELECT 1 FROM banned_users WHERE user_id = ?', (str(user_id),))
        return self.cursor.fetchone() is not None

    def ban_user(self, user_id):
        self.cursor.execute('INSERT OR IGNORE INTO banned_users (user_id) VALUES (?)', (str(user_id),))
        self.conn.commit()

    def unban_user(self, user_id):
        self.cursor.execute('DELETE FROM banned_users WHERE user_id = ?', (str(user_id),))
        self.conn.commit()

    def get_banned_users(self):
        self.cursor.execute('SELECT user_id FROM banned_users')
        return [row[0] for row in self.cursor.fetchall()]

    def add_admin(self, user_id):
        self.cursor.execute('INSERT OR IGNORE INTO admin_users (user_id) VALUES (?)', (str(user_id),))
        self.conn.commit()
        ADMIN_IDS.add(int(user_id))

    def remove_admin(self, user_id):
        self.cursor.execute('DELETE FROM admin_users WHERE user_id = ?', (str(user_id),))
        self.conn.commit()
        if int(user_id) in ADMIN_IDS:
            ADMIN_IDS.remove(int(user_id))

    def get_admins(self):
        self.cursor.execute('SELECT user_id FROM admin_users')
        return [row[0] for row in self.cursor.fetchall()]

    def backup_data(self):
        """Backup all data to a file"""
        data = {
            'vps_instances': self.get_all_vps(),
            'usage_stats': {},
            'system_settings': {},
            'banned_users': self.get_banned_users(),
            'admin_users': self.get_admins()
        }
        
        # Get usage stats
        self.cursor.execute('SELECT * FROM usage_stats')
        for row in self.cursor.fetchall():
            data['usage_stats'][row[0]] = row[1]
            
        # Get system settings
        self.cursor.execute('SELECT * FROM system_settings')
        for row in self.cursor.fetchall():
            data['system_settings'][row[0]] = row[1]
            
        with open(BACKUP_FILE, 'wb') as f:
            pickle.dump(data, f)
            
        return True

    def restore_data(self):
        """Restore data from backup file"""
        if not os.path.exists(BACKUP_FILE):
            return False
            
        try:
            with open(BACKUP_FILE, 'rb') as f:
                data = pickle.load(f)
                
            # Clear all tables
            self.cursor.execute('DELETE FROM vps_instances')
            self.cursor.execute('DELETE FROM usage_stats')
            self.cursor.execute('DELETE FROM system_settings')
            self.cursor.execute('DELETE FROM banned_users')
            self.cursor.execute('DELETE FROM admin_users')
            
            # Restore VPS instances
            for token, vps in data['vps_instances'].items():
                columns = ', '.join(vps.keys())
                placeholders = ', '.join('?' for _ in vps)
                self.cursor.execute(f'INSERT INTO vps_instances ({columns}) VALUES ({placeholders})', tuple(vps.values()))
            
            # Restore usage stats
            for key, value in data['usage_stats'].items():
                self.cursor.execute('INSERT INTO usage_stats (key, value) VALUES (?, ?)', (key, value))
                
            # Restore system settings
            for key, value in data['system_settings'].items():
                self.cursor.execute('INSERT INTO system_settings (key, value) VALUES (?, ?)', (key, value))
                
            # Restore banned users
            for user_id in data['banned_users']:
                self.cursor.execute('INSERT INTO banned_users (user_id) VALUES (?)', (user_id,))
                
            # Restore admin users
            for user_id in data['admin_users']:
                self.cursor.execute('INSERT INTO admin_users (user_id) VALUES (?)', (user_id,))
                ADMIN_IDS.add(int(user_id))
                
            self.conn.commit()
            return True
        except Exception as e:
            logger.error(f"Data restore failed: {e}")
            return False

    def close(self):
        self.conn.close()

def check_docker_available():
    """Check if Docker is available and running"""
    try:
        result = subprocess.run(['docker', 'version', '--format', '{{.Server.Version}}'], 
                              capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            docker_version = result.stdout.strip()
            logger.info(f"Docker detected - Version: {docker_version}")
            return True
        else:
            logger.error(f"Docker check failed: {result.stderr}")
            return False
    except FileNotFoundError:
        logger.error("Docker command not found - Is Docker installed?")
        return False
    except subprocess.TimeoutExpired:
        logger.error("Docker check timed out")
        return False
    except Exception as e:
        logger.error(f"Docker verification error: {e}")
        return False

def check_docker_permissions():
    """Check if we have permission to use Docker"""
    try:
        result = subprocess.run(['docker', 'ps', '-q'], 
                              capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            logger.info("Docker access confirmed")
            return True
        else:
            if "permission denied" in result.stderr.lower():
                logger.error("Docker access denied - Check permissions")
                return False
            else:
                logger.error(f"Docker access failed: {result.stderr}")
                return False
    except Exception as e:
        logger.error(f"Permission check error: {e}")
        return False

def initialize_docker_client():
    """Initialize Docker client with better error handling"""
    try:
        if not check_docker_available():
            logger.error("Docker service unavailable")
            return None
            
        if not check_docker_permissions():
            logger.error("Insufficient Docker access rights")
            return None
            
        connection_methods = [
            lambda: docker.from_env(),
            lambda: docker.DockerClient(base_url='unix:///var/run/docker.sock'),
            lambda: docker.DockerClient(base_url='tcp://localhost:2375'),
            lambda: docker.DockerClient(base_url='unix:///run/user/1000/docker.sock'),
        ]
        
        for i, method in enumerate(connection_methods):
            try:
                logger.info(f"Testing Docker connection method {i+1}")
                client = method()
                client.ping()
                logger.info(f"Docker connected via method {i+1}")
                return client
            except Exception as e:
                logger.warning(f"Connection method {i+1} failed: {e}")
                continue
                
        logger.error("All Docker connection attempts failed")
        return None
        
    except Exception as e:
        logger.error(f"Docker setup error: {e}")
        return None

# Initialize bot with command prefix '/'
class VPSBot(commands.Bot):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.db = Database(DB_FILE)
        self.session = None
        self.docker_client = None
        self.system_stats = {
            'cpu_usage': 0,
            'memory_usage': 0,
            'disk_usage': 0,
            'network_io': (0, 0),
            'last_updated': 0
        }
        self.my_persistent_views = {}
        self.status_index = 0
        self.status_messages = [
            {"type": discord.ActivityType.playing, "name": "Managing CloudVPS"},
            {"type": discord.ActivityType.playing, "name": "Powered by Subhanplays"}
        ]

    async def setup_hook(self):
        self.session = aiohttp.ClientSession()
        try:
            logger.info("Starting Docker services...")
            self.docker_client = initialize_docker_client()
            if self.docker_client:
                logger.info("✅ Docker services ready")
                self.loop.create_task(self.update_system_stats())
                self.loop.create_task(self.anti_miner_monitor())
                await self.reconnect_containers()
            else:
                logger.warning("⚠️ Docker unavailable - VPS features disabled")
            
            self.status_rotation.start()
            await self.restore_persistent_views()
        except Exception as e:
            logger.error(f"Service initialization failed: {e}")

    @tasks.loop(seconds=10)
    async def status_rotation(self):
        """Rotate through different status messages"""
        if not self.is_ready():
            return
            
        status = self.status_messages[self.status_index]
        activity = discord.Activity(type=status["type"], name=status["name"])
        await self.change_presence(activity=activity)
        
        self.status_index = (self.status_index + 1) % len(self.status_messages)

    @status_rotation.before_loop
    async def before_status_rotation(self):
        await self.wait_until_ready()

    async def reconnect_containers(self):
        """Reconnect to existing containers on startup"""
        if not self.docker_client:
            logger.warning("Skipping container reconnect - Docker unavailable")
            return
            
        for token, vps in list(self.db.get_all_vps().items()):
            if vps['status'] == 'running':
                try:
                    container = self.docker_client.containers.get(vps['container_id'])
                    if container.status != 'running':
                        container.start()
                    logger.info(f"Container restored: {vps['vps_id']}")
                except docker.errors.NotFound:
                    logger.warning(f"Container missing: {vps['container_id']}")
                    self.db.remove_vps(token)
                except Exception as e:
                    logger.error(f"Container restart failed: {e}")

    async def restore_persistent_views(self):
        """Restore persistent views after restart"""
        pass

    async def anti_miner_monitor(self):
        """Periodically check for mining activities"""
        if not self.docker_client:
            return
            
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                for token, vps in self.db.get_all_vps().items():
                    if vps['status'] != 'running':
                        continue
                    try:
                        container = self.docker_client.containers.get(vps['container_id'])
                        if container.status != 'running':
                            continue
                        
                        exec_result = container.exec_run("ps aux")
                        output = exec_result.output.decode().lower()
                        
                        for pattern in MINER_PATTERNS:
                            if pattern in output:
                                logger.warning(f"Mining detected: {vps['vps_id']}")
                                container.stop()
                                self.db.update_vps(token, {'status': 'suspended'})
                                try:
                                    owner = await self.fetch_user(int(vps['created_by']))
                                    await owner.send(f"🚨 Your VPS {vps['vps_id']} was suspended due to mining activity.")
                                except:
                                    pass
                                break
                    except Exception as e:
                        logger.error(f"Security scan failed: {e}")
            except Exception as e:
                logger.error(f"Monitor error: {e}")
            await asyncio.sleep(300)

    async def update_system_stats(self):
        """Update system statistics periodically"""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                cpu_percent = psutil.cpu_percent(interval=1)
                mem = psutil.virtual_memory()
                disk = psutil.disk_usage('/')
                net_io = psutil.net_io_counters()
                
                self.system_stats = {
                    'cpu_usage': cpu_percent,
                    'memory_usage': mem.percent,
                    'memory_used': mem.used / (1024 ** 3),
                    'memory_total': mem.total / (1024 ** 3),
                    'disk_usage': disk.percent,
                    'disk_used': disk.used / (1024 ** 3),
                    'disk_total': disk.total / (1024 ** 3),
                    'network_sent': net_io.bytes_sent / (1024 ** 2),
                    'network_recv': net_io.bytes_recv / (1024 ** 2),
                    'last_updated': time.time()
                }
            except Exception as e:
                logger.error(f"Stats update failed: {e}")
            await asyncio.sleep(30)

    async def close(self):
        self.status_rotation.cancel()
        await super().close()
        if self.session:
            await self.session.close()
        if self.docker_client:
            self.docker_client.close()
        self.db.close()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = VPSBot(command_prefix='/', intents=intents, help_command=None)

# Helper functions
def generate_token():
    return ''.join(random.choices(string.ascii_letters + string.digits, k=24))

def generate_vps_id():
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=10))

def generate_ssh_password():
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    return ''.join(random.choices(chars, k=16))

def has_admin_role(ctx):
    if isinstance(ctx, discord.Interaction):
        user_id = ctx.user.id
        roles = ctx.user.roles
    else:
        user_id = ctx.author.id
        roles = ctx.author.roles
    
    if user_id in ADMIN_IDS:
        return True
    
    return any(role.id == ADMIN_ROLE_ID for role in roles)

async def capture_ssh_session_line(process):
    try:
        while True:
            output = await process.stdout.readline()
            if not output:
                break
            output = output.decode('utf-8').strip()
            if "ssh session:" in output:
                return output.split("ssh session:")[1].strip()
        return None
    except Exception as e:
        logger.error(f"SSH capture failed: {e}")
        return None

async def run_docker_command(container_id, command, timeout=120):
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", container_id, *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
            if process.returncode != 0:
                raise Exception(f"Command error: {stderr.decode()}")
            return True, stdout.decode()
        except asyncio.TimeoutError:
            process.kill()
            raise Exception(f"Command timeout after {timeout}s")
    except Exception as e:
        logger.error(f"Docker command failed: {e}")
        return False, str(e)

async def build_custom_image(vps_id, username, root_password, user_password, base_image=DEFAULT_OS_IMAGE):
    try:
        temp_dir = f"temp_dockerfiles/{vps_id}"
        os.makedirs(temp_dir, exist_ok=True)
        
        dockerfile_content = DOCKERFILE_TEMPLATE.format(
            base_image=base_image,
            root_password=root_password,
            username=username,
            user_password=user_password,
            welcome_message=WELCOME_MESSAGE,
            watermark=WATERMARK,
            vps_id=vps_id
        )
        
        dockerfile_path = os.path.join(temp_dir, "Dockerfile")
        with open(dockerfile_path, 'w') as f:
            f.write(dockerfile_content)
        
        image_tag = f"cloudvps/{vps_id.lower()}:latest"
        build_process = await asyncio.create_subprocess_exec(
            "docker", "build", "-t", image_tag, temp_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        
        stdout, stderr = await build_process.communicate()
        
        if build_process.returncode != 0:
            raise Exception(f"Build failed: {stderr.decode()}")
        
        return image_tag
    except Exception as e:
        logger.error(f"Image creation failed: {e}")
        raise
    finally:
        try:
            if os.path.exists(temp_dir):
                shutil.rmtree(temp_dir)
        except Exception as e:
            logger.error(f"Cleanup failed: {e}")

async def setup_container(container_id, status_msg, memory, username, vps_id=None, use_custom_image=False):
    try:
        if isinstance(status_msg, discord.Interaction):
            await status_msg.followup.send("🔍 Checking VPS status...", ephemeral=True)
        else:
            await status_msg.edit(content="🔍 Checking VPS status...")
            
        container = bot.docker_client.containers.get(container_id)
        if container.status != "running":
            if isinstance(status_msg, discord.Interaction):
                await status_msg.followup.send("🚀 Starting VPS...", ephemeral=True)
            else:
                await status_msg.edit(content="🚀 Starting VPS...")
            container.start()
            await asyncio.sleep(5)

        ssh_password = generate_ssh_password()
        
        if not use_custom_image:
            if isinstance(status_msg, discord.Interaction):
                await status_msg.followup.send("📦 Installing system packages...", ephemeral=True)
            else:
                await status_msg.edit(content="📦 Installing system packages...")
                
            success, output = await run_docker_command(container_id, ["apt-get", "update"])
            if not success:
                raise Exception(f"Package update failed: {output}")

            packages = [
                "tmate", "neofetch", "screen", "wget", "curl", "htop", "nano", "vim", 
                "openssh-server", "sudo", "ufw", "git", "docker.io", "systemd", "systemd-sysv"
            ]
            success, output = await run_docker_command(container_id, ["apt-get", "install", "-y"] + packages)
            if not success:
                raise Exception(f"Package installation failed: {output}")

        if isinstance(status_msg, discord.Interaction):
            await status_msg.followup.send("🔐 Setting up SSH access...", ephemeral=True)
        else:
            await status_msg.edit(content="🔐 Setting up SSH access...")
            
        if not use_custom_image:
            user_setup_commands = [
                f"useradd -m -s /bin/bash {username}",
                f"echo '{username}:{ssh_password}' | chpasswd",
                f"usermod -aG sudo {username}",
                "sed -i 's/#PermitRootLogin prohibit-password/PermitRootLogin no/' /etc/ssh/sshd_config",
                "sed -i 's/#PasswordAuthentication yes/PasswordAuthentication yes/' /etc/ssh/sshd_config",
                "service ssh restart"
            ]
            
            for cmd in user_setup_commands:
                success, output = await run_docker_command(container_id, ["bash", "-c", cmd])
                if not success:
                    raise Exception(f"User setup failed: {output}")

        if isinstance(status_msg, discord.Interaction):
            await status_msg.followup.send("🎨 Configuring CloudVPS...", ephemeral=True)
        else:
            await status_msg.edit(content="🎨 Configuring CloudVPS...")
            
        welcome_cmd = f"echo '{WELCOME_MESSAGE}' > /etc/motd && echo 'echo \"{WELCOME_MESSAGE}\"' >> /home/{username}/.bashrc"
        success, output = await run_docker_command(container_id, ["bash", "-c", welcome_cmd])
        if not success:
            logger.warning(f"Welcome message setup failed: {output}")

        if not vps_id:
            vps_id = generate_vps_id()
        hostname_cmd = f"echo 'cloudvps-{vps_id}' > /etc/hostname && hostname cloudvps-{vps_id}"
        success, output = await run_docker_command(container_id, ["bash", "-c", hostname_cmd])
        if not success:
            raise Exception(f"Hostname setup failed: {output}")

        if isinstance(status_msg, discord.Interaction):
            await status_msg.followup.send("⚙️ Applying resource limits...", ephemeral=True)
        else:
            await status_msg.edit(content="⚙️ Applying resource limits...")
            
        memory_bytes = memory * 1024 * 1024 * 1024
        success, output = await run_docker_command(container_id, ["bash", "-c", f"echo {memory_bytes} > /sys/fs/cgroup/memory.max"])
        if not success:
            logger.warning(f"Memory limit setup failed: {output}")

        success, output = await run_docker_command(container_id, ["bash", "-c", f"echo '{WATERMARK}' > /etc/machine-info"])
        if not success:
            logger.warning(f"System info setup failed: {output}")

        security_commands = [
            "ufw allow ssh",
            "ufw --force enable",
            "apt-get -y autoremove",
            "apt-get clean",
            f"chown -R {username}:{username} /home/{username}",
            f"chmod 700 /home/{username}"
        ]
        
        for cmd in security_commands:
            success, output = await run_docker_command(container_id, ["bash", "-c", cmd])
            if not success:
                logger.warning(f"Security setup failed: {cmd}")

        if isinstance(status_msg, discord.Interaction):
            await status_msg.followup.send("✅ CloudVPS setup complete!", ephemeral=True)
        else:
            await status_msg.edit(content="✅ CloudVPS setup complete!")
            
        return True, ssh_password, vps_id
    except Exception as e:
        error_msg = f"VPS setup failed: {str(e)}"
        logger.error(error_msg)
        if isinstance(status_msg, discord.Interaction):
            await status_msg.followup.send(f"❌ {error_msg}", ephemeral=True)
        else:
            await status_msg.edit(content=f"❌ {error_msg}")
        return False, None, None

# Bot commands
@bot.hybrid_command(name='help', description='View available commands')
async def show_commands(ctx):
    try:
        embed = discord.Embed(title="🌐 CloudVPS Manager - Commands", color=0x00ff00)
        
        embed.add_field(name="👤 User Commands", value="""
`/vps_create` - Deploy new VPS (Admin only)
`/vps_connect <token>` - Access your VPS
`/vps_list` - View your VPS instances  
`/vps_manage <vps_id>` - Control your VPS
`/vps_transfer <vps_id> <user>` - Transfer VPS ownership
`/vps_info <vps_id>` - Check VPS resources
`/vps_password <vps_id>` - Reset SSH password
`/vps_shell <vps_id>` - Get shell access
`/vps_console <vps_id>` - Direct console access
`/vps_usage` - View your usage stats
""", inline=False)
        
        if has_admin_role(ctx):
            embed.add_field(name="🛠️ Admin Commands", value="""
`/vps_all` - List all VPS instances
`/vps_delete <vps_id>` - Remove VPS
`/system_stats` - System overview
`/vps_cleanup` - Remove inactive VPS
`/admin_add <user>` - Grant admin access
`/admin_remove <user>` - Revoke admin (Owner only)
`/admin_list` - View admins
`/system_info` - Detailed system info
`/container_limit <max>` - Set container limit
`/global_stats` - Global usage stats
`/vps_migrate <vps_id>` - Migrate VPS
`/vps_stop <vps_id>` - Emergency stop
`/vps_remove <vps_id>` - Force remove
`/vps_suspend <vps_id>` - Suspend VPS
`/vps_resume <vps_id>` - Resume VPS
`/vps_modify <vps_id> <memory> <cpu> <disk>` - Adjust specs
`/user_ban <user>` - Ban user
`/user_unban <user>` - Unban user
`/banned_list` - Banned users
`/data_backup` - Backup data
`/data_restore` - Restore data
`/bot_reinstall` - Reinstall bot (Owner only)
""", inline=False)
        
        await ctx.send(embed=embed)
    except Exception as e:
        logger.error(f"Help command failed: {e}")
        await ctx.send("💥 Command failed - Please try again later")

@bot.hybrid_command(name='vps_create', description='Deploy new CloudVPS instance')
@app_commands.describe(
    memory="RAM allocation in GB",
    cpu="CPU core count", 
    disk="Storage space in GB",
    owner="VPS owner user",
    os_image="Operating system image",
    use_custom_image="Use optimized CloudVPS image"
)
async def create_vps_command(ctx, memory: int, cpu: int, disk: int, owner: discord.Member, 
                           os_image: str = DEFAULT_OS_IMAGE, use_custom_image: bool = True):
    if not has_admin_role(ctx):
        await ctx.send("🔒 Admin access required", ephemeral=True)
        return

    if bot.db.is_user_banned(owner.id):
        await ctx.send("🚫 User is banned from VPS creation", ephemeral=True)
        return

    if not ctx.guild:
        await ctx.send("🌍 Server-only command", ephemeral=True)
        return

    if not bot.docker_client:
        await ctx.send("🐳 Docker services unavailable - Contact support", ephemeral=True)
        return

    try:
        if memory < 1 or memory > 512:
            await ctx.send("💾 RAM must be 1-512GB", ephemeral=True)
            return
        if cpu < 1 or cpu > 32:
            await ctx.send("⚡ CPU cores must be 1-32", ephemeral=True)
            return
        if disk < 10 or disk > 1000:
            await ctx.send("💿 Storage must be 10-1000GB", ephemeral=True)
            return

        containers = bot.docker_client.containers.list(all=True)
        if len(containers) >= bot.db.get_setting('max_containers', MAX_CONTAINERS):
            await ctx.send(f"📊 Server capacity reached ({bot.db.get_setting('max_containers')} max)", ephemeral=True)
            return

        if bot.db.get_user_vps_count(owner.id) >= bot.db.get_setting('max_vps_per_user', MAX_VPS_PER_USER):
            await ctx.send(f"📦 {owner.mention} has max VPS instances ({bot.db.get_setting('max_vps_per_user')})", ephemeral=True)
            return

        status_msg = await ctx.send("🚀 Launching your CloudVPS...")

        memory_bytes = memory * 1024 * 1024 * 1024
        vps_id = generate_vps_id()
        username = owner.name.lower().replace(" ", "_")[:20]
        root_password = generate_ssh_password()
        user_password = generate_ssh_password()
        token = generate_token()

        if use_custom_image:
            await status_msg.edit(content="🔨 Building custom image...")
            try:
                image_tag = await build_custom_image(vps_id, username, root_password, user_password, os_image)
            except Exception as e:
                await status_msg.edit(content=f"❌ Image build failed: {str(e)}")
                return

            await status_msg.edit(content="⚙️ Initializing container...")
            try:
                container = bot.docker_client.containers.run(
                    image_tag,
                    detach=True,
                    privileged=True,
                    hostname=f"cloudvps-{vps_id}",
                    mem_limit=memory_bytes,
                    cpu_period=100000,
                    cpu_quota=int(cpu * 100000),
                    cap_add=["ALL"],
                    network=DOCKER_NETWORK,
                    volumes={
                        f'cloudvps-{vps_id}': {'bind': '/data', 'mode': 'rw'}
                    },
                    restart_policy={"Name": "always"}
                )
            except Exception as e:
                await status_msg.edit(content=f"❌ Container start failed: {str(e)}")
                return
        else:
            await status_msg.edit(content="⚙️ Initializing container...")
            try:
                container = bot.docker_client.containers.run(
                    os_image,
                    detach=True,
                    privileged=True,
                    hostname=f"cloudvps-{vps_id}",
                    mem_limit=memory_bytes,
                    cpu_period=100000,
                    cpu_quota=int(cpu * 100000),
                    cap_add=["ALL"],
                    command="tail -f /dev/null",
                    tty=True,
                    network=DOCKER_NETWORK,
                    volumes={
                        f'cloudvps-{vps_id}': {'bind': '/data', 'mode': 'rw'}
                    },
                    restart_policy={"Name": "always"}
                )
            except docker.errors.ImageNotFound:
                await status_msg.edit(content=f"⚠️ OS image unavailable, using {DEFAULT_OS_IMAGE}")
                container = bot.docker_client.containers.run(
                    DEFAULT_OS_IMAGE,
                    detach=True,
                    privileged=True,
                    hostname=f"cloudvps-{vps_id}",
                    mem_limit=memory_bytes,
                    cpu_period=100000,
                    cpu_quota=int(cpu * 100000),
                    cap_add=["ALL"],
                    command="tail -f /dev/null",
                    tty=True,
                    network=DOCKER_NETWORK,
                    volumes={
                        f'cloudvps-{vps_id}': {'bind': '/data', 'mode': 'rw'}
                    },
                    restart_policy={"Name": "always"}
                )
                os_image = DEFAULT_OS_IMAGE

        await status_msg.edit(content="🔧 Configuring your VPS...")
        await asyncio.sleep(5)

        setup_success, ssh_password, _ = await setup_container(
            container.id, 
            status_msg, 
            memory, 
            username, 
            vps_id,
            use_custom_image=use_custom_image
        )
        if not setup_success:
            raise Exception("VPS configuration failed")

        await status_msg.edit(content="🔐 Establishing secure connection...")

        exec_cmd = await asyncio.create_subprocess_exec(
            "docker", "exec", container.id, "tmate", "-F",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        ssh_session_line = await capture_ssh_session_line(exec_cmd)
        if not ssh_session_line:
            raise Exception("Connection setup failed")
        
        vps_data = {
            "token": token,
            "vps_id": vps_id,
            "container_id": container.id,
            "memory": memory,
            "cpu": cpu,
            "disk": disk,
            "username": username,
            "password": ssh_password,
            "root_password": root_password if use_custom_image else None,
            "created_by": str(owner.id),
            "created_at": str(datetime.datetime.now()),
            "tmate_session": ssh_session_line,
            "watermark": WATERMARK,
            "os_image": os_image,
            "restart_count": 0,
            "last_restart": None,
            "status": "running",
            "use_custom_image": use_custom_image
        }
        
        bot.db.add_vps(vps_data)
        
        try:
            embed = discord.Embed(title="🎉 CloudVPS Ready!", color=0x00ff00)
            embed.add_field(name="🆔 VPS ID", value=vps_id, inline=True)
            embed.add_field(name="💾 RAM", value=f"{memory}GB", inline=True)
            embed.add_field(name="⚡ CPU", value=f"{cpu} cores", inline=True)
            embed.add_field(name="💿 Storage", value=f"{disk}GB", inline=True)
            embed.add_field(name="👤 User", value=username, inline=True)
            embed.add_field(name="🔑 User Pass", value=f"||{ssh_password}||", inline=False)
            if use_custom_image:
                embed.add_field(name="🔑 Root Pass", value=f"||{root_password}||", inline=False)
            embed.add_field(name="🔒 SSH Session", value=f"```{ssh_session_line}```", inline=False)
            embed.add_field(name="🔌 Direct SSH", value=f"```ssh {username}@<server>```", inline=False)
            embed.add_field(name="💡 Tips", value="Your CloudVPS is ready! Install software and customize as needed.", inline=False)
            
            await owner.send(embed=embed)
            await status_msg.edit(content=f"✅ CloudVPS deployed for {owner.mention}! Check your DMs for access details.")
        except discord.Forbidden:
            await status_msg.edit(content=f"📧 Couldn't DM {owner.mention} - Enable server DMs")
            
    except Exception as e:
        error_msg = f"💥 VPS creation failed: {str(e)}"
        logger.error(error_msg)
        await ctx.send(error_msg)
        if 'container' in locals():
            try:
                container.stop()
                container.remove()
            except Exception as e:
                logger.error(f"Cleanup failed: {e}")

@bot.hybrid_command(name='vps_list', description='View your CloudVPS instances')
async def list_vps(ctx):
    try:
        user_vps = bot.db.get_user_vps(ctx.author.id)
        
        if not user_vps:
            await ctx.send("📭 No CloudVPS instances found", ephemeral=True)
            return

        embed = discord.Embed(title="🌐 Your CloudVPS Instances", color=0x0099ff)
        
        for vps in user_vps:
            try:
                container = bot.docker_client.containers.get(vps["container_id"]) if vps["container_id"] else None
                status = vps['status'].capitalize() if vps.get('status') else "Unknown"
            except Exception as e:
                status = "Missing"

            embed.add_field(
                name=f"CloudVPS {vps['vps_id']}",
                value=f"""
Status: {status}
RAM: {vps.get('memory', '?')}GB
CPU: {vps.get('cpu', '?')} cores
Storage: {vps.get('disk', '?')}GB
User: {vps.get('username', '?')}
OS: {vps.get('os_image', DEFAULT_OS_IMAGE)}
Created: {vps.get('created_at', '?')}
Restarts: {vps.get('restart_count', 0)}
""",
                inline=False
            )
        
        await ctx.send(embed=embed)
    except Exception as e:
        logger.error(f"List command failed: {e}")
        await ctx.send(f"💥 Failed to list VPS: {str(e)}")

@bot.hybrid_command(name='vps_all', description='View all CloudVPS instances (Admin only)')
async def admin_list_vps(ctx):
    if not has_admin_role(ctx):
        await ctx.send("🔒 Admin access required", ephemeral=True)
        return

    try:
        all_vps = bot.db.get_all_vps()
        if not all_vps:
            await ctx.send("📭 No VPS instances found", ephemeral=True)
            return

        embed = discord.Embed(title="🌐 All CloudVPS Instances", color=0x0099ff)
        valid_vps_count = 0
        
        for token, vps in all_vps.items():
            try:
                user = await bot.fetch_user(int(vps.get("created_by", "0")))
                username = user.name if user else "Unknown User"
            except Exception as e:
                username = "Unknown User"

            try:
                container = bot.docker_client.containers.get(vps.get("container_id", "")) if vps.get("container_id") else None
                container_status = container.status if container else "Missing"
            except Exception as e:
                container_status = "Missing"

            status = vps.get('status', "Unknown").capitalize()

            vps_info = f"""
Owner: {username}
Status: {status} (Container: {container_status})
RAM: {vps.get('memory', '?')}GB
CPU: {vps.get('cpu', '?')} cores
Storage: {vps.get('disk', '?')}GB
User: {vps.get('username', '?')}
OS: {vps.get('os_image', DEFAULT_OS_IMAGE)}
Created: {vps.get('created_at', '?')}
Restarts: {vps.get('restart_count', 0)}
"""

            embed.add_field(
                name=f"CloudVPS {vps.get('vps_id', '?')}",
                value=vps_info,
                inline=False
            )
            valid_vps_count += 1

        if valid_vps_count == 0:
            await ctx.send("📭 No active VPS instances", ephemeral=True)
            return

        embed.set_footer(text=f"Total VPS: {valid_vps_count}")
        await ctx.send(embed=embed)
    except Exception as e:
        logger.error(f"Admin list failed: {e}")
        await ctx.send(f"💥 Failed to list VPS: {str(e)}")

@bot.hybrid_command(name='vps_connect', description='Access your CloudVPS')
@app_commands.describe(
    token="Your VPS access token"
)
async def connect_vps(ctx, token: str):
    vps = bot.db.get_vps_by_token(token)
    if not vps:
        await ctx.send("🔑 Invalid access token", ephemeral=True)
        return
        
    if str(ctx.author.id) != vps["created_by"] and not has_admin_role(ctx):
        await ctx.send("🚫 Access denied to this VPS", ephemeral=True)
        return

    try:
        try:
            container = bot.docker_client.containers.get(vps["container_id"])
            if container.status != "running":
                container.start()
                await asyncio.sleep(5)
        except:
            await ctx.send("🌐 VPS instance unavailable", ephemeral=True)
            return

        exec_cmd = await asyncio.create_subprocess_exec(
            "docker", "exec", vps["container_id"], "tmate", "-F",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        ssh_session_line = await capture_ssh_session_line(exec_cmd)
        if not ssh_session_line:
            raise Exception("Connection failed")

        bot.db.update_vps(token, {"tmate_session": ssh_session_line})
        
        embed = discord.Embed(title="🔗 CloudVPS Access", color=0x0099ff)
        embed.add_field(name="👤 Username", value=vps["username"], inline=True)
        embed.add_field(name="🔑 Password", value=f"||{vps.get('password', 'Not set')}||", inline=True)
        embed.add_field(name="🔒 SSH Session", value=f"```{ssh_session_line}```", inline=False)
        embed.add_field(name="📖 Instructions", value="""
1. Copy the SSH session command
2. Open terminal and paste
3. Press Enter to connect
4. You're in your CloudVPS!

Alternative direct SSH:
```ssh {username}@<server>```
""".format(username=vps["username"]), inline=False)
        
        await ctx.author.send(embed=embed)
        await ctx.send("✅ Connection details sent to your DMs! Use the SSH command to access your CloudVPS.", ephemeral=True)
        
    except discord.Forbidden:
        await ctx.send("📧 Enable DMs from server members", ephemeral=True)
    except Exception as e:
        logger.error(f"Connect failed: {e}")
        await ctx.send(f"💥 Connection failed: {str(e)}", ephemeral=True)

@bot.event
async def on_ready():
    logger.info(f'{bot.user} is online!')
    
    if bot.docker_client:
        for token, vps in bot.db.get_all_vps().items():
            if vps['status'] == 'running':
                try:
                    container = bot.docker_client.containers.get(vps["container_id"])
                    if container.status != "running":
                        container.start()
                        logger.info(f"VPS started: {vps['vps_id']}")
                except docker.errors.NotFound:
                    logger.warning(f"VPS missing: {vps['container_id']}")
                except Exception as e:
                    logger.error(f"VPS start failed: {e}")
    
    try:
        synced_commands = await bot.tree.sync()
        logger.info(f"Commands synced: {len(synced_commands)}")
    except Exception as e:
        logger.error(f"Command sync failed: {e}")

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CheckFailure):
        await ctx.send("🔒 Insufficient permissions", ephemeral=True)
    elif isinstance(error, commands.CommandNotFound):
        await ctx.send("❌ Unknown command - Use /help", ephemeral=True)
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"📝 Missing: {error.param.name}", ephemeral=True)
    else:
        logger.error(f"Command error: {error}")
        await ctx.send(f"💥 Command failed", ephemeral=True)

# Run the bot
if __name__ == "__main__":
    try:
        os.makedirs("temp_dockerfiles", exist_ok=True)
        os.makedirs("migrations", exist_ok=True)
        
        bot.run(TOKEN)
    except Exception as e:
        logger.error(f"Bot crashed: {e}")
        traceback.print_exc()
