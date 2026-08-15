import os
import sys
import random
import logging
import asyncio
from datetime import datetime, timezone
import discord
from discord import app_commands
from discord.ext import commands
import aiosqlite
from aiohttp import web

# ---------------------------------------------------------
# Logging Setup
# ---------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("MultiBotManager")

# ---------------------------------------------------------
# Environment & Multiple Token Support
# ---------------------------------------------------------
PORT = int(os.getenv("PORT", "8080"))

# Parse comma-separated tokens from DISCORD_TOKENS (or single DISCORD_TOKEN as fallback)
RAW_TOKENS = os.getenv("DISCORD_TOKENS") or os.getenv("DISCORD_TOKEN", "")
BOT_TOKENS = [t.strip() for t in RAW_TOKENS.split(",") if t.strip()]

if not BOT_TOKENS:
    logger.critical("No bot tokens found! Set DISCORD_TOKENS or DISCORD_TOKEN in environment variables.")
    sys.exit(1)

# Default Config Data
DEFAULT_PROFILES = {
    1: {"name": "Laughter", "emojis": ["😂", "🤣", "💀", "😭"]},
    2: {"name": "Hype", "emojis": ["🔥", "⚡", "🚀", "🙌"]},
    3: {"name": "Approval", "emojis": ["👍", "👌", "💯", "✨"]},
    4: {"name": "Love", "emojis": ["❤️", "💖", "🥰", "😍"]},
    5: {"name": "Eyes", "emojis": ["👀", "🧐", "🤔"]}
}

DEFAULT_PROMPTS = [
    "What's everyone playing today? 🎮",
    "Question of the day: What's a hot take you have about gaming/movies? 🍿",
    "Anyone up for an event or group match later today? 🏆"
]

# ---------------------------------------------------------
# Database Handler (Per-Bot Isolated Tables or Files)
# ---------------------------------------------------------
async def init_db(db_path: str):
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                enabled INTEGER DEFAULT 1,
                base_probability REAL DEFAULT 0.25,
                min_delay INTEGER DEFAULT 2,
                max_delay INTEGER DEFAULT 10,
                cooldown_seconds INTEGER DEFAULT 30,
                prompts_enabled INTEGER DEFAULT 0,
                active_threshold INTEGER DEFAULT 15,
                normal_threshold INTEGER DEFAULT 5,
                quiet_threshold INTEGER DEFAULT 1
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS enabled_channels (
                guild_id INTEGER, channel_id INTEGER, PRIMARY KEY (guild_id, channel_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reaction_profiles (
                guild_id INTEGER, profile_id INTEGER, name TEXT, emojis TEXT, PRIMARY KEY (guild_id, profile_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS conversation_prompts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, prompt_text TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS message_logs (
                guild_id INTEGER, timestamp REAL
            )
        """)
        await db.commit()

async def ensure_guild_defaults(db_path: str, guild_id: int):
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT guild_id FROM guild_settings WHERE guild_id = ?", (guild_id,)) as cursor:
            if not await cursor.fetchone():
                await db.execute("INSERT INTO guild_settings (guild_id) VALUES (?)", (guild_id,))
                for pid, pdata in DEFAULT_PROFILES.items():
                    await db.execute(
                        "INSERT INTO reaction_profiles (guild_id, profile_id, name, emojis) VALUES (?, ?, ?, ?)",
                        (guild_id, pid, pdata["name"], ",".join(pdata["emojis"]))
                    )
                for prompt in DEFAULT_PROMPTS:
                    await db.execute(
                        "INSERT INTO conversation_prompts (guild_id, prompt_text) VALUES (?, ?)",
                        (guild_id, prompt)
                    )
                await db.commit()

# ---------------------------------------------------------
# Custom Bot Class to Encapsulate Instance State
# ---------------------------------------------------------
class EngagementBot(commands.Bot):
    def __init__(self, bot_index: int, token: str):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        
        self.bot_index = bot_index
        self.token = token
        self.db_path = f"engagement_bot_{bot_index}.db"
        self.channel_cooldowns = {}
        self.reacted_messages = set()

        self.setup_commands()

    async def setup_hook(self):
        await init_db(self.db_path)

    async def record_message(self, guild_id: int):
        now = datetime.now(timezone.utc).timestamp()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT INTO message_logs (guild_id, timestamp) VALUES (?, ?)", (guild_id, now))
            await db.execute("DELETE FROM message_logs WHERE timestamp < ?", (now - 900,))
            await db.commit()

    async def get_activity_state(self, guild_id: int):
        now = datetime.now(timezone.utc).timestamp()
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM message_logs WHERE guild_id = ? AND timestamp >= ?",
                (guild_id, now - 900)
            ) as cursor:
                row = await cursor.fetchone()
                msg_count = row[0] if row else 0

            async with db.execute(
                "SELECT active_threshold, normal_threshold, quiet_threshold FROM guild_settings WHERE guild_id = ?",
                (guild_id,)
            ) as cursor:
                settings = await cursor.fetchone()
                active_t, normal_t, quiet_t = settings if settings else (15, 5, 1)

        if msg_count >= active_t: return "ACTIVE", msg_count, 1.25
        elif msg_count >= normal_t: return "NORMAL", msg_count, 1.0
        elif msg_count >= quiet_t: return "QUIET", msg_count, 0.4
        else: return "INACTIVE", msg_count, 0.0

    def setup_commands(self):
        @self.event
        async def on_ready():
            logger.info(f"[Bot #{self.bot_index}] Logged in as {self.user} (ID: {self.user.id})")
            for guild in self.guilds:
                await ensure_guild_defaults(self.db_path, guild.id)
            try:
                synced = await self.tree.sync()
                logger.info(f"[Bot #{self.bot_index}] Synced {len(synced)} command(s).")
            except Exception as e:
                logger.error(f"[Bot #{self.bot_index}] Sync error: {e}")

        @self.event
        async def on_message(message: discord.Message):
            if message.author.bot or not message.guild:
                return
            if message.content.startswith(self.command_prefix) or message.content.startswith("/"):
                return

            guild_id = message.guild.id
            channel_id = message.channel.id
            now = datetime.now(timezone.utc).timestamp()

            await ensure_guild_defaults(self.db_path, guild_id)
            await self.record_message(guild_id)

            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    "SELECT 1 FROM enabled_channels WHERE guild_id = ? AND channel_id = ?",
                    (guild_id, channel_id)
                ) as cursor:
                    if not await cursor.fetchone():
                        return

                async with db.execute(
                    "SELECT enabled, base_probability, min_delay, max_delay, cooldown_seconds FROM guild_settings WHERE guild_id = ?",
                    (guild_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    if not row or not row[0]:
                        return
                    _, base_prob, min_delay, max_delay, cooldown = row

            if (now - self.channel_cooldowns.get((guild_id, channel_id), 0)) < cooldown:
                return
            if message.id in self.reacted_messages:
                return

            state, _, multiplier = await self.get_activity_state(guild_id)
            if state == "INACTIVE" or random.random() > min(base_prob * multiplier, 1.0):
                return

            self.reacted_messages.add(message.id)
            if len(self.reacted_messages) > 1000: self.reacted_messages.pop()

            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute("SELECT emojis FROM reaction_profiles WHERE guild_id = ?", (guild_id,)) as cursor:
                    profiles = await cursor.fetchall()
                    if not profiles: return
                    chosen_profile_emojis = random.choice(profiles)[0].split(",")

            emoji = random.choice(chosen_profile_emojis).strip()

            async def delayed_react():
                await asyncio.sleep(random.uniform(min_delay, max_delay))
                try:
                    await message.add_reaction(emoji)
                    self.channel_cooldowns[(guild_id, channel_id)] = datetime.now(timezone.utc).timestamp()
                except (discord.Forbidden, discord.HTTPException):
                    pass

            asyncio.create_task(delayed_react())

        # Slash Commands
        engage_group = app_commands.Group(name="engage", description="Manage engagement settings.")

        @engage_group.command(name="status", description="Check status.")
        @app_commands.checks.has_permissions(manage_guild=True)
        async def status(interaction: discord.Interaction):
            state, msg_count, _ = await self.get_activity_state(interaction.guild_id)
            embed = discord.Embed(title=f"⚙️ Status ({self.user.name})", color=discord.Color.blue())
            embed.add_field(name="Activity Level", value=f"**{state}** ({msg_count} msgs/15m)")
            await interaction.response.send_message(embed=embed, ephemeral=True)

        self.tree.add_command(engage_group)

# ---------------------------------------------------------
# Shared Web Server (Keeps ALL Bots Awake 24/7)
# ---------------------------------------------------------
async def handle_ping(request):
    bot_count = len(request.app["bots"])
    return web.Response(text=f"Multi-bot system active! Running {bot_count} bot(s).", status=200)

async def start_web_server(bots):
    app = web.Application()
    app["bots"] = bots
    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_ping)
    
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Shared HTTP Web Server running on port {PORT}")

# ---------------------------------------------------------
# Application Entry Point (Asynchronous Concurrent Runner)
# ---------------------------------------------------------
async def main():
    bots = [EngagementBot(idx + 1, token) for idx, token in enumerate(BOT_TOKENS)]
    
    # Start web server for UptimeRobot
    await start_web_server(bots)

    # Launch all bots concurrently
    logger.info(f"Starting {len(bots)} Discord bot instance(s)...")
    await asyncio.gather(*(bot.start(bot.token) for bot in bots))

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Multi-bot process interrupted and shutting down gracefully.")
