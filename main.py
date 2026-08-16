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
# Environment & Multiple Token Parsing
# ---------------------------------------------------------
PORT = int(os.getenv("PORT", "8080"))

# Supports comma-separated tokens for 10+ bots
RAW_TOKENS = os.getenv("DISCORD_TOKENS") or os.getenv("DISCORD_TOKEN", "")
BOT_TOKENS = [t.strip() for t in RAW_TOKENS.split(",") if t.strip()]

if not BOT_TOKENS:
    logger.critical("No tokens provided! Set DISCORD_TOKENS with comma-separated bot tokens.")
    sys.exit(1)

logger.info(f"Loaded {len(BOT_TOKENS)} bot token(s) for execution.")

# Default Configuration Structures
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
# Database Initialization & Management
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
# Memory-Optimized Discord Bot Class
# ---------------------------------------------------------
class MemoryOptimizedEngagementBot(commands.Bot):
    def __init__(self, bot_index: int, token: str):
        # Explicitly configure lightweight intents
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = False
        intents.presences = False

        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
            # RAM Optimizations for 10+ Instances
            max_messages=50,                           # Caps message cache from 1000 down to 50
            chunk_guilds_at_startup=False,             # Disables caching whole member lists on start
            member_cache_flags=discord.MemberCacheFlags.none() # Disables member object caching in RAM
        )
        
        self.bot_index = bot_index
        self.token = token
        self.db_path = f"engagement_bot_{bot_index}.db"
        self.channel_cooldowns = {}
        self.reacted_messages = set()

        self.setup_handlers()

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

    def setup_handlers(self):
        @self.event
        async def on_ready():
            logger.info(f"[Bot #{self.bot_index}] Online as {self.user} (ID: {self.user.id})")
            for guild in self.guilds:
                await ensure_guild_defaults(self.db_path, guild.id)
            try:
                synced = await self.tree.sync()
                logger.info(f"[Bot #{self.bot_index}] Synced {len(synced)} command(s).")
            except Exception as e:
                logger.error(f"[Bot #{self.bot_index}] Sync failed: {e}")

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
            if len(self.reacted_messages) > 200: # Tight cache limit per bot
                self.reacted_messages.pop()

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

        @engage_group.command(name="status", description="View bot status.")
        @app_commands.checks.has_permissions(manage_guild=True)
        async def status(interaction: discord.Interaction):
            state, msg_count, _ = await self.get_activity_state(interaction.guild_id)
            
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    "SELECT enabled, base_probability, cooldown_seconds FROM guild_settings WHERE guild_id = ?",
                    (interaction.guild_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    enabled, prob, cooldown = row if row else (1, 1.0, 6)

            embed = discord.Embed(title=f"⚙️ Status ({self.user.name})", color=discord.Color.blue())
            embed.add_field(name="Instance ID", value=f"Bot #{self.bot_index}", inline=True)
            embed.add_field(name="Activity Level", value=f"**{state}** ({msg_count} msgs/15m)", inline=True)
            embed.add_field(name="Probability", value=f"{int(prob * 100)}%", inline=True)
            embed.add_field(name="Cooldown", value=f"{cooldown}s", inline=True)
            embed.add_field(name="Enabled", value="Yes" if enabled else "No", inline=True)
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @engage_group.command(name="probability", description="Set reaction probability percentage (1-100).")
        @app_commands.checks.has_permissions(manage_guild=True)
        async def set_probability(interaction: discord.Interaction, percent: int):
            if percent < 1 or percent > 100:
                await interaction.response.send_message("Please provide a percentage between 1 and 100.", ephemeral=True)
                return
            
            prob_val = percent / 100.0
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "UPDATE guild_settings SET base_probability = ? WHERE guild_id = ?",
                    (prob_val, interaction.guild_id)
                )
                await db.commit()
            
            await interaction.response.send_message(f"✅ Reaction probability set to **{percent}%**.", ephemeral=True)

        @engage_group.command(name="cooldown", description="Set reaction cooldown in seconds.")
        @app_commands.checks.has_permissions(manage_guild=True)
        async def set_cooldown(interaction: discord.Interaction, seconds: int):
            if seconds < 1:
                await interaction.response.send_message("Cooldown must be at least 1 second.", ephemeral=True)
                return
            
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "UPDATE guild_settings SET cooldown_seconds = ? WHERE guild_id = ?",
                    (seconds, interaction.guild_id)
                )
                await db.commit()
            
            await interaction.response.send_message(f"✅ Channel cooldown set to **{seconds} seconds**.", ephemeral=True)

        @engage_group.command(name="channel", description="Toggle reactions in this channel.")
        @app_commands.checks.has_permissions(manage_guild=True)
        async def toggle_channel(interaction: discord.Interaction):
            guild_id = interaction.guild_id
            channel_id = interaction.channel_id
            
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    "SELECT 1 FROM enabled_channels WHERE guild_id = ? AND channel_id = ?",
                    (guild_id, channel_id)
                ) as cursor:
                    exists = await cursor.fetchone()
                
                if exists:
                    await db.execute("DELETE FROM enabled_channels WHERE guild_id = ? AND channel_id = ?", (guild_id, channel_id))
                    msg = "❌ Reactions **disabled** in this channel."
                else:
                    await db.execute("INSERT INTO enabled_channels (guild_id, channel_id) VALUES (?, ?)", (guild_id, channel_id))
                    msg = "✅ Reactions **enabled** in this channel."
                
                await db.commit()
            
            await interaction.response.send_message(msg, ephemeral=True)

        self.tree.add_command(engage_group)

# ---------------------------------------------------------
# Web Server Ping Handler (Keeps All 10+ Bots Alive)
# ---------------------------------------------------------
async def handle_ping(request):
    bot_count = len(request.app["bots"])
    return web.Response(text=f"Multi-bot system active. {bot_count} bot instance(s) running smoothly.", status=200)

async def start_web_server(bots):
    app = web.Application()
    app["bots"] = bots
    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_ping)
    
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Shared HTTP Web Server initialized on port {PORT}")

# ---------------------------------------------------------
# Concurrent Application Runner
# ---------------------------------------------------------
async def main():
    bots = [MemoryOptimizedEngagementBot(idx + 1, token) for idx, token in enumerate(BOT_TOKENS)]
    
    # Start Keep-Alive Server
    await start_web_server(bots)

    # Launch all 10+ bots concurrently on single loop
    logger.info(f"Initializing startup for {len(bots)} memory-optimized bot(s)...")
    await asyncio.gather(*(bot.start(bot.token) for bot in bots))

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Multi-bot process interrupted. Graceful shutdown executed.")
        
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
