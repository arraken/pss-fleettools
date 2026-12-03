import logging
from typing import Optional

import discord
from discord.ext import commands

LOG_CHANNEL_ID = 1485646667196923914
DEV_GUILD_ID = 1266151057835294730

def describe_interaction(interaction: discord.Interaction) -> str:
    """Server/channel/user context for log lines."""
    guild = interaction.guild
    where = f"guild={guild.name} ({guild.id})" if guild else f"guild_id={interaction.guild_id} (unknown/DM)"
    return f"user={interaction.user}, {where}, channel={interaction.channel_id}"


class FleetToolsBot(commands.Bot):
    def __init__(self, intents: discord.Intents | None = None):
        if intents is None:
            intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)

        self.logger = logging.getLogger("FleetWarsBot")
        # These are set during setup_hook after the engine is ready
        self.api_manager = None
        self.cache_manager = None
        self.timer_monitor = None

    async def setup_hook(self) -> None:
        #from handlers.databasehandler import init_engine
        from classes.apimanager import ApiManager
        from classes.cachemanager import CacheManager
        from classes.commands import Commands
        from cogs.prestigeplanner import PrestigePlanner
        from cogs.timermonitor import TimerMonitor
        from database import DatabaseManager

        self.database_manager = DatabaseManager(self)
        await self.database_manager.async_init()
        #await init_engine()

        self.api_manager = ApiManager(self)
        self.cache_manager = CacheManager(self)
        timer_monitor = TimerMonitor(self)
        self.timer_monitor = timer_monitor

        await self.cache_manager.load_active_engagements_from_db()
        await self.cache_manager.load_galaxy_systems_from_db()

        await self.add_cog(timer_monitor)
        await self.add_cog(Commands(self))
        await self.add_cog(PrestigePlanner(self))

        self.tree.error(self.on_app_command_error)
        self._setup_discord_logging()

        await self.tree.sync()
        await self.tree.sync(guild=discord.Object(id=DEV_GUILD_ID))
        self.logger.info("Command tree synced.")

    def _setup_discord_logging(self) -> None:
        from classes.discordloghandler import DiscordLogHandler

        handler = DiscordLogHandler(self, LOG_CHANNEL_ID)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        handler.start()
        logging.getLogger().addHandler(handler)

    async def on_app_command_error(self, interaction: discord.Interaction, error: Exception) -> None:
        cmd = interaction.command.name if interaction.command else "unknown"
        ctx = describe_interaction(interaction)
        cause = getattr(error, "original", error)
        if isinstance(cause, discord.NotFound) and cause.code == 10062:
            # Interaction token expired (>3s before ack); nothing can be sent back.
            self.logger.warning(f"Interaction expired before /{cmd} could respond ({ctx})")
            return
        self.logger.error(f"Unhandled error in /{cmd} ({ctx}): {error}", exc_info=error)
        msg = "❌ Something went wrong running that command."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass

    async def on_ready(self) -> None:
        self.logger.info(f"Logged in as {self.user} ({self.user.id})")
        await self._load_market_watch_channels()
        await self._purge_left_guild_routes()

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self.deregister_guild_routes(guild.id, reason="bot removed from guild")

    async def deregister_guild_routes(self, guild_id: int, channel_type: Optional[str] = None, reason: str = "") -> None:
        """Remove a guild's alert-channel rows from the DB and its pusher routes from memory."""
        from handlers import databasehandler
        from handlers.databasehandler import get_session

        try:
            async with get_session() as session:
                removed = await databasehandler.delete_guild_alert_channels(session, guild_id, channel_type)
                if channel_type is None:
                    removed += await databasehandler.delete_guild_fleet_alerts(session, guild_id)
                if channel_type in (None, "market"):
                    removed += await databasehandler.delete_guild_alert_channels(session, guild_id, "marketwatch")
            if self.api_manager:
                self.api_manager.clear_guild_pusher_channels(guild_id, channel_type)
            self.logger.warning(
                f"Deregistered {removed} alert channel row(s) for guild {guild_id}"
                f"{f' ({channel_type})' if channel_type else ''}: {reason}")
        except Exception as e:
            self.logger.error(f"Failed to deregister routes for guild {guild_id}: {e}", exc_info=e)

    async def _purge_left_guild_routes(self) -> None:
        """On startup, drop pusher routes for guilds the bot is no longer in."""
        if not self.api_manager:
            return
        stale = {gid for guilds in self.api_manager.pusher_routes().values() for gid in guilds if self.get_guild(gid) is None}
        for gid in stale:
            await self.deregister_guild_routes(gid, reason="bot is no longer in guild")

    async def _load_market_watch_channels(self) -> None:
        """Load configured pusher channel routes from the DB and (re)start the pusher if any are set."""
        import pssapi
        from handlers import databasehandler
        from handlers.databasehandler import get_session

        try:
            total = 0
            async with get_session() as session:
                for channel_type in pssapi.enums.PusherChannelType:
                    if channel_type == pssapi.enums.PusherChannelType.INCOMING_MESSAGES_PRIVATE:
                        continue
                    rows = await databasehandler.get_all_alert_channels(session, channel_type=channel_type.value)
                    if channel_type == pssapi.enums.PusherChannelType.MARKET:
                        # Legacy rows stored before channel types were generalised.
                        rows += await databasehandler.get_all_alert_channels(session, channel_type="marketwatch")
                    channels = {row.guild_id: row.channel_id for row in rows}
                    self.api_manager.load_pusher_channels(channel_type.value, channels)
                    total += len(channels)
            if total:
                self.api_manager.start_market_watch()
                self.logger.info(f"Pusher auto-started with {total} channel route(s).")
        except Exception as e:
            self.logger.error(f"Failed to load pusher channels: {e}", exc_info=e)

    async def retrieve_channel(self, channel_id: int) -> Optional[discord.TextChannel]:
        """Fetch a channel by ID from cache, falling back to an API call."""
        if not channel_id:
            return None
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except Exception:
                return None
        return channel

