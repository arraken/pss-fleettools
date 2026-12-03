from typing import Optional, TYPE_CHECKING
import asyncio

import discord
import pssapi
from discord import app_commands
from discord.ext import commands

from classes.bot import describe_interaction
from handlers import fleetwarshandler, databasehandler
from handlers.databasehandler import get_session

if TYPE_CHECKING:
    from classes.bot import FleetToolsBot

DEV_GUILD_ID = 1266151057835294730

class Commands(commands.Cog):
    def __init__(self, bot: "FleetToolsBot"):
        self.bot = bot

    @app_commands.command(name="engagements", description="Show all currently active fleet engagements")
    async def engagements(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        try:
            active = self.bot.cache_manager._CacheManager__active_engagements
            embed = await fleetwarshandler.create_engagement_embed_option(active)
            await interaction.followup.send(embed=embed)

        except Exception as e:
            self.bot.logger.error(f"Error in /engagements ({describe_interaction(interaction)}): {e}", exc_info=e)
            await interaction.followup.send("❌ Error fetching engagements.", ephemeral=True)

    @app_commands.command(name="engagement_stats", description="Show detailed stats for a specific engagement")
    @app_commands.describe(engagement_id="The engagement ID to look up")
    async def engagement_stats(self, interaction: discord.Interaction, engagement_id: int) -> None:
        await interaction.response.defer()
        try:
            embed, view = await fleetwarshandler.create_engagement_detail_embed(self.bot, engagement_id)
            if view:
                await interaction.followup.send(embed=embed, view=view)
            else:
                await interaction.followup.send(embed=embed)
        except Exception as e:
            self.bot.logger.error(f"Error in /engagement_stats ({describe_interaction(interaction)}): {e}", exc_info=e)
            await interaction.followup.send("❌ Error fetching engagement stats.", ephemeral=True)

    @app_commands.command(name="galaxy_status", description="View all star systems with cooldown times and owners")
    async def galaxy_status(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await interaction.followup.send("🔄 Fetching galaxy data for all systems... This may take a moment.", ephemeral=True)
        systems_data = await fleetwarshandler.get_fleet_wars_status(self.bot)

        # Group systems by owner
        groups: dict[str, list] = {}
        for system in systems_data:
            owner = system.get('owner') or "Unknown"
            groups.setdefault(owner, []).append(system)

        # Within each group: under attack first, attackable (cooldown_seconds == 0) first, then sorted by cooldown_seconds asc
        def sort_key(s):
            if s.get('under_attack'):
                return (0, 0)
            secs = s.get('cooldown_seconds', 0)
            return (1 if secs == 0 else 2, secs)

        for owner in groups:
            groups[owner].sort(key=sort_key)

        # Sort fleet groups: "Unowned" last, errors last, then alphabetical
        def group_sort_key(owner):
            if owner == "Error":
                return (2, owner)
            if owner.lower() == "unowned":
                return (1, owner)
            return (0, owner.lower())

        sorted_owners = sorted(groups.keys(), key=group_sort_key)

        embed = discord.Embed(
            title="🌌 Fleet Wars System Status",
            color=discord.Color.purple()
        )

        # Build a flat list of lines per fleet: bold header + system lines
        # Then distribute across exactly 3 columns (fields) by line count.
        all_blocks: list[list[str]] = []
        for owner in sorted_owners:
            systems = groups[owner]
            block = [f"**{owner}**"]
            for system in systems:
                if system.get('under_attack'):
                    icon = "🟡"
                elif system.get('cooldown_seconds', 0) == 0:
                    icon = "🟢"
                else:
                    icon = "🔴"
                block.append(f"{icon} {system['name']} • {system['cooldown']}")
            all_blocks.append(block)

        # Flatten to a single ordered list of lines for distribution
        all_lines: list[str] = []
        for block in all_blocks:
            all_lines.extend(block)
            all_lines.append("")  # blank separator between fleets

        # Remove trailing blank
        while all_lines and all_lines[-1] == "":
            all_lines.pop()

        # Distribute lines across 3 columns as evenly as possible,
        # but never split a fleet block across columns.
        # Greedily fill each column up to ~1/3 of total lines.
        target = len(all_lines) / 3
        columns: list[list[str]] = [[], [], []]
        col_idx = 0
        current_count = 0

        for block in all_blocks:
            block_with_sep = block + [""]
            # Move to next column if we've hit the target and aren't on the last column
            if current_count >= target * (col_idx + 1) and col_idx < 2:
                col_idx += 1
            columns[col_idx].extend(block_with_sep)
            current_count += len(block_with_sep)

        # Strip trailing blanks from each column and join
        for i, col in enumerate(columns):
            while col and col[-1] == "":
                col.pop()
            value = "\n".join(col) if col else "\u200b"
            # Truncate to Discord's 1024 char field limit
            if len(value) > 1024:
                value = value[:1021] + "…"
            embed.add_field(name="\u200b", value=value, inline=True)

        embed.set_footer(text="🟢 Attackable NOW  •  🟡 Active Engagement  •  🔴 On cooldown")
        embed.timestamp = discord.utils.utcnow()

        await interaction.followup.send(embed=embed)

    @app_commands.command(name="prestige_calculator", description="Generates prestige paths (if any) for the crew for that player")
    @app_commands.choices(min_rarity=[
        app_commands.Choice(name="1 Stars/Common/White", value="Common"),
        app_commands.Choice(name="2 Stars/Elite/Green", value="Elite"),
        app_commands.Choice(name="3 Stars/Unique/Blue", value="Unique"),
        app_commands.Choice(name="4 Stars/Epic/Purple", value="Epic"),
        app_commands.Choice(name="5 Stars/Hero/Orange", value="Hero"),])
    async def prestige_calculator(self, interaction: discord.Interaction, player_name: str, target_crew_name: str,
                                  exclude: Optional[str] = None, min_rarity: str = "Common", min_level: int = 1):
        await interaction.response.defer()
        self.bot.logger.info(
            f"/prestige_calculator by {interaction.user} player={player_name!r} target={target_crew_name!r} "
            f"exclude={exclude!r} min_rarity={min_rarity} min_level={min_level}")
        try:
            await asyncio.wait_for(
                self._prestige_calculator_impl(interaction, player_name, target_crew_name, exclude, min_rarity,
                                               min_level),
                timeout=180)
        except asyncio.TimeoutError:
            self.bot.logger.error(
                f"/prestige_calculator timed out after 180s ({describe_interaction(interaction)}): player={player_name!r} target={target_crew_name!r} "
                f"exclude={exclude!r} min_rarity={min_rarity} min_level={min_level}")
            await interaction.followup.send("❌ The prestige calculation timed out. Please try again later.")
        except Exception as e:
            self.bot.logger.error(
                f"Error in /prestige_calculator ({describe_interaction(interaction)}): player={player_name!r} target={target_crew_name!r}: {e}",
                exc_info=e)
            await interaction.followup.send("❌ Error calculating prestige paths.")

    async def _prestige_calculator_impl(self, interaction: discord.Interaction, player_name: str,
                                        target_crew_name: str, exclude: Optional[str], min_rarity: str,
                                        min_level: int):
        from handlers import prestigehandler

        # Get player
        users = await self.bot.api_manager.get_user_by_name(player_name)
        if not users:
            return await interaction.followup.send(f"❌ Player not found: {player_name}")
        player = users[0]

        # Get target crew
        target_crews = await self.bot.api_manager.get_crew_by_name(target_crew_name)
        if not target_crews:
            return await interaction.followup.send(f"❌ Could not find crew named: {target_crew_name}")
        target_crew = target_crews[0] if isinstance(target_crews, list) else target_crews

        # Get player's crew
        raw_crew_list = await self.bot.api_manager.get_ship_characters_by_user_name(player_name)
        if not raw_crew_list:
            return await interaction.followup.send(f"❌ Could not retrieve crew for {player_name}")

        player_crew = await prestigehandler.generate_crewmember_list_from_raw(raw_crew_list)

        # Filter crew by minimum rarity FIRST (before exclusions)
        if min_rarity != "Common":
            original_crew_count = len(player_crew)
            player_crew = prestigehandler.filter_crew_by_minimum_rarity(self.bot, player_crew, min_rarity)
            filtered_count = original_crew_count - len(player_crew)
            if filtered_count > 0:
                self.bot.logger.info(f"Filtered out {filtered_count} crew below {min_rarity} rarity for {player_name}")

        if min_level > 1:
            original_crew_count = len(player_crew)
            player_crew = prestigehandler.filter_crew_by_level(self.bot, player_crew, min_level)
            filtered_count = original_crew_count - len(player_crew)
            if filtered_count > 0:
                self.bot.logger.info(
                    f"Filtered out {filtered_count} crew below level {min_level} rarity for {player_name}")

        # Handle exclusions AFTER rarity filter
        excluded_crew_names = []
        if exclude:
            player_crew, excluded_crew_names = await prestigehandler.resolve_excluded_crew(exclude, player_crew,
                                                                                           self.bot)

        # Use prestige recipes from cache_manager (loads from storage or rebuilds if needed)
        if not self.bot.cache_manager.api_prestige_recipes:
            await interaction.followup.send("⏳ Prestige recipes still loading, please try again in a moment...")
            return

        # Find prestige paths
        paths, missing_crew_status = await prestigehandler.find_prestige_paths(
            self.bot,
            player_crew,
            target_crew.character_design_id,
            self.bot.cache_manager.api_prestige_recipes
        )

        # Create and send embed
        embed = await prestigehandler.create_prestige_embed(
            player_name,
            target_crew,
            paths,
            missing_crew_status,
            excluded_crew_names if excluded_crew_names else None,
            min_rarity if min_rarity != "Common" else None,
        )
        # Only pass view if it's not None
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="regen_prestige", description="regen prestige recipes")
    @app_commands.checks.has_permissions(administrator=True)
    async def regen_prestige_recipes(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self.bot.cache_manager.rebuild_prestige_recipes()
        await interaction.followup.send("Prestige recipes have been regenerated")

    @app_commands.command(name="player_history", description="Show a player's entire recorded history as a table image")
    @app_commands.describe(player="Player name or numeric player ID")
    async def player_history(self, interaction: discord.Interaction, player: str):
        from pss_fleet_data.core.exceptions import UserNotFoundError
        from handlers import playerhistoryhandler

        await interaction.response.defer()
        try:
            try:
                user_id, player_name = await playerhistoryhandler.resolve_player(self.bot, player)
            except playerhistoryhandler.PlayerNotFoundError as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)
                return

            try:
                history = await playerhistoryhandler.fetch_full_user_history(self.bot, user_id)
            except UserNotFoundError:
                await interaction.followup.send(
                    f"❌ **{player_name}** was not found in any tournament history data.", ephemeral=True
                )
                return
            if not history:
                await interaction.followup.send(f"❌ No history found for **{player_name}**.", ephemeral=True)
                return

            player_name = playerhistoryhandler.get_latest_player_name(history, player_name)
            rows = await playerhistoryhandler.build_history_rows(self.bot, player_name, history)
            image_buffer = playerhistoryhandler.render_history_image(player_name, rows)

            file = discord.File(image_buffer, filename=f"{player_name}_history.png")
            await interaction.followup.send(file=file)
        except Exception as e:
            self.bot.logger.error(f"Error in /player_history ({describe_interaction(interaction)}): {e}", exc_info=e)
            await interaction.followup.send("❌ Error fetching player history.", ephemeral=True)

    @app_commands.command(name="graph", description="Plot tournament stars (live during a tournament, otherwise the last one)")
    @app_commands.describe(
        division="Division letter (A-D, any case)",
        places="Range of places, e.g. 1-5 or 1 to 5",
        period="Length of period, e.g. '1 day 12 hours' (minute, hour, day, week, month)",
    )
    @app_commands.guild_only()
    async def graph(self, interaction: discord.Interaction, division: Optional[str] = None,
                    places: Optional[str] = None, period: Optional[str] = None):
        from handlers import graphhandler

        division = division.strip().lower() if division else None
        if division and division not in ("a", "b", "c", "d"):
            await interaction.response.send_message("❌ Division must be A, B, C or D.", ephemeral=True)
            return

        await interaction.response.defer()
        try:
            image = await graphhandler.build_graph(self.bot, division, places, period)
            await interaction.followup.send(file=discord.File(image, filename="graph.png"))
        except graphhandler.GraphInputError as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
        except Exception as e:
            self.bot.logger.error(f"Error in /graph ({describe_interaction(interaction)}): {e}", exc_info=e)
            await interaction.followup.send("❌ Error generating graph.", ephemeral=True)

    @app_commands.command(name="search_engagements", description="Search engagements for the fleet name and number of engagements to return")
    @app_commands.describe(fleet_name="Fleet name to search for", limit="Number of engagements to return (default: 5)", invasion_type="Type of invasion to filter by (default: None)")
    async def search_engagements(self, interaction: discord.Interaction, fleet_name: str, limit: int = 5, invasion_type: str = "None"):
        await interaction.response.defer()
        if limit > 20:
            await interaction.followup.send("❌ Limit cannot exceed 20.", ephemeral=True)
            return
        try:
            engagements = await fleetwarshandler.search_engagements_by_fleet(self.bot, fleet_name, limit, invasion_type)
            if not engagements:
                await interaction.followup.send(f"❌ No engagements found for fleet: {fleet_name}", ephemeral=True)
                return

            embed = await fleetwarshandler.create_engagement_search_embed(engagements, fleet_name)
            await interaction.followup.send(embed=embed)
        except Exception as e:
            self.bot.logger.error(f"Error in /search_engagements ({describe_interaction(interaction)}): {e}", exc_info=e)
            await interaction.followup.send("❌ Error searching engagements.", ephemeral=True)

    @app_commands.command(name="helpfleettools", description="List all available FleetTools commands and their arguments")
    async def helpfleettools(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="FleetTools — Command Reference",
            description="Below are all available commands and their arguments.",
            color=discord.Color.blurple(),
        )
        embed.timestamp = discord.utils.utcnow()

        embed.add_field(
            name="`/engagements`",
            value=("Show all currently active fleet war engagements."),
            inline=False,
        )

        embed.add_field(
            name="`/engagement_stats`",
            value=(
                "Show detailed statistics for a specific engagement.\n"
                "**Required**\n"
                "• `engagement_id` — the numeric ID of the engagement to look up, use `/engagements` for numbers"),
            inline=False,
        )

        embed.add_field(
            name="`/galaxy_status`",
            value=(
                "View all star systems with their current owners and cooldown timers.\n"
                "Systems are grouped by owner fleet, with attackable systems shown first.\n"
            ),
            inline=False,
        )

        embed.add_field(
            name="`/prestige_calculator`",
            value=(
                "Find prestige crafting paths to reach a target crew using a player's current roster.\n"
                "**Required**\n"
                "• `player_name` — exact in-game player name to look up\n"
                "• `target_crew_name` — name of the crew you want to craft\n"
                "**Optional**\n"
                "• `exclude` — comma-separated crew names to exclude from the calculation\n"
                "• `min_rarity` — ignore crew below this rarity tier *(default: Common)*\n"
                "  › `Common` · `Elite` · `Unique` · `Epic` · `Hero`"
            ),
            inline=False,
        )

        embed.add_field(
            name="`/prestige_planner`",
            value=(
                "Plan several prestiges in a row from your roster (all replies are private).\n"
                "• `plan player_name target_crew` — pick the two crew to combine; they're reserved and the result "
                "becomes a planned crew usable in later steps\n"
                "• `roster player_name [refresh]` — ✅ available · ✨ planned · 🔒 used\n"
                "• `history player_name` — every step so far\n"
                "• `undo player_name` — remove the latest unfinished step\n"
                "• `reset player_name` — clear the plan and reload your crew"
            ),
            inline=False,
        )

        embed.add_field(
            name="`/set_pusher_channel`",
            value=(
                "**Admin only.** Routes a live PSS feed (market or public chat) to a channel in this server.\n"
                "**Required**\n"
                "• `channel_type` — feed to route (autocomplete), e.g. `market`, `public-en`, `public-global`.\n"
                "**Optional**\n"
                "• `channel` — the text channel to post to. Omit to remove that feed from this server."
            ),
            inline=False,
        )

        embed.add_field(
            name="`/engagement_alerts`",
            value=(
                "**Admin only.** Sets up new-engagement alerts for this server. Run with no options to see the current setup.\n"
                "**Optional**\n"
                "• `channel` — where alerts are posted.\n"
                "• `fleet` — fleet name or ID to watch (alerts when it attacks or defends). Run again to register more fleets.\n"
                "• `role` — with `fleet`: role pinged when that fleet is the defender.\n"
                "• `remove` — with `fleet` removes it; alone removes the alert channel."
            ),
            inline=False,
        )

        embed.add_field(
            name="`/player_history`",
            value=(
                "Show a player's entire recorded month-by-month history (rank, fleet, division, stars, trophies) "
                "as a spreadsheet-style image. Missing months are shown as `-`.\n"
                "**Required**\n"
                "• `player` — a player name or a numeric player ID"
            ),
            inline=False,
        )

        embed.set_footer(text="FleetTools  •  Use / to autocomplete any command")
        await interaction.response.send_message(embed=embed, ephemeral=True)

        if interaction.user.id == 210545386580869121:  # Only show this debug message to the bot owner
            for guild in self.bot.guilds:
                self.bot.logger.info(f"Found guild: {guild.name} - ID: {guild.id}")


    @app_commands.command(name="market_watch", description="(Re)starts the market watch background feed")
    async def market_watch_command(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            self.bot.api_manager.start_market_watch()
            await interaction.followup.send("✅ Market watch (re)started — check logs for the live feed.", ephemeral=True)
        except Exception as e:
            self.bot.logger.error(f"[market_watch] Failed to start market watch: {e}", exc_info=e)
            await interaction.followup.send(f"❌ Market watch failed to start: `{e}`", ephemeral=True)

    @staticmethod
    def _routable_pusher_types() -> list:
        # Private user messages are deliberately not routable to Discord.
        return [t for t in pssapi.enums.PusherChannelType if t != pssapi.enums.PusherChannelType.INCOMING_MESSAGES_PRIVATE]

    async def _pusher_type_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = current.lower()
        return [
            app_commands.Choice(name=f"{t.name.replace('_', ' ').title()} ({t.value})", value=t.value)
            for t in self._routable_pusher_types()
            if current in t.value.lower() or current in t.name.lower().replace("_", " ")
        ][:25]

    @app_commands.command(name="set_pusher_channel", description="Route a live PSS feed (market / public chat) to a channel, or remove it")
    @app_commands.describe(
        channel_type="Which PSS feed to route",
        channel="Channel to post to. Leave blank to remove this feed from the server.",
    )
    @app_commands.autocomplete(channel_type=_pusher_type_autocomplete)
    @app_commands.checks.has_permissions(administrator=True)
    async def set_pusher_channel(self, interaction: discord.Interaction, channel_type: str, channel: Optional[discord.TextChannel] = None):
        await interaction.response.defer(ephemeral=True)

        if interaction.guild is None:
            await interaction.followup.send("❌ This command can only be used in a server.", ephemeral=True)
            return

        valid = {t.value: t for t in self._routable_pusher_types()}
        if channel_type not in valid:
            await interaction.followup.send("❌ Unknown channel type — pick one from the autocomplete list.", ephemeral=True)
            return

        guild_id = interaction.guild.id
        label = valid[channel_type].name.replace("_", " ").title()
        legacy = channel_type == pssapi.enums.PusherChannelType.MARKET.value

        try:
            async with get_session() as session:
                if channel is None:
                    removed = await databasehandler.delete_alert_channel(session, guild_id, channel_type=channel_type)
                    if legacy:
                        removed = await databasehandler.delete_alert_channel(session, guild_id, channel_type="marketwatch") or removed
                    self.bot.api_manager.clear_pusher_channel(channel_type, guild_id)
                    if removed:
                        await interaction.followup.send(f"🛑 `{channel_type}` ({label}) feed removed from this server.", ephemeral=True)
                    else:
                        await interaction.followup.send(f"ℹ️ `{channel_type}` ({label}) was not configured for this server.", ephemeral=True)
                else:
                    await databasehandler.upsert_alert_channel(session, guild_id, channel.id, channel_type=channel_type)
                    if legacy:
                        await databasehandler.delete_alert_channel(session, guild_id, channel_type="marketwatch")
                    self.bot.api_manager.set_pusher_channel(channel_type, guild_id, channel.id)
                    await interaction.followup.send(f"✅ `{channel_type}` ({label}) will now post to {channel.mention}.", ephemeral=True)
        except Exception as e:
            self.bot.logger.error(f"Error in /set_pusher_channel ({describe_interaction(interaction)}): {e}", exc_info=e)
            await interaction.followup.send("❌ Failed to update the pusher channel.", ephemeral=True)

    @app_commands.command(name="engagement_alerts", description="Configure this server's engagement alerts (channel, fleets, ping role)")
    @app_commands.describe(
        channel="Channel to post alerts in",
        fleet="Fleet name or numeric fleet ID to get alerts for (as attacker or defender)",
        role="Role to ping when that fleet is being attacked (optional)",
        remove="Remove the given fleet, or the alert channel if no fleet is given",
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def engagement_alerts(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None,
                                fleet: Optional[str] = None, role: Optional[discord.Role] = None, remove: bool = False):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild.id
        fleet = fleet.strip() if fleet else None

        if fleet and fleet.isdigit():
            try:
                alliance = await self.bot.api_manager.get_alliance(int(fleet))
            except Exception as e:
                self.bot.logger.error(f"/engagement_alerts: fleet ID lookup failed for {fleet}: {e}", exc_info=e)
                alliance = None
            if not alliance or not getattr(alliance, "alliance_name", None):
                await interaction.followup.send(f"❌ No fleet found with ID `{fleet}`.", ephemeral=True)
                return
            fleet = alliance.alliance_name

        if fleet == "":
            fleet = None

        try:
            lines: list[str] = []
            async with get_session() as session:
                if remove:
                    if fleet:
                        removed = await databasehandler.delete_guild_fleet_alerts(session, guild_id, fleet)
                        lines.append(f"🛑 **{fleet}** removed from alerts." if removed else f"ℹ️ **{fleet}** wasn't registered.")
                    else:
                        removed = await databasehandler.delete_alert_channel(session, guild_id, "engagements")
                        lines.append("🛑 Alert channel removed — alerts are off." if removed else "ℹ️ No alert channel was set.")
                else:
                    if channel:
                        await databasehandler.upsert_alert_channel(session, guild_id, channel.id, "engagements")
                        lines.append(f"✅ Alerts will post in {channel.mention}.")
                    if fleet:
                        await databasehandler.upsert_guild_fleet_alert(session, guild_id, fleet, role.id if role else None)
                        lines.append(f"✅ Registered **{fleet}**" + (f", pinging {role.mention} when it's attacked." if role else "."))
                    elif role:
                        lines.append("⚠️ Provide `fleet` along with `role` to set a ping role.")

                channel_row = await databasehandler.get_alert_channel(session, guild_id, "engagements")
                fleet_rows = await databasehandler.get_guild_fleet_alerts(session, guild_id)

            lines.append("")
            lines.append("**Current setup**")
            lines.append(f"Channel: <#{channel_row.channel_id}>" if channel_row else "Channel: not set")
            if fleet_rows:
                for row in fleet_rows:
                    lines.append(f"• **{row.fleet_name}** — " + (f"<@&{row.role_id}>" if row.role_id else "no ping role"))
            else:
                lines.append("Fleets: none registered")
            if not channel_row or not fleet_rows:
                lines.append("\nAlerts are sent only once both a channel and at least one fleet are set.")

            await interaction.followup.send("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            self.bot.logger.error(f"Error in /engagement_alerts ({describe_interaction(interaction)}): {e}", exc_info=e)
            await interaction.followup.send("❌ Failed to update engagement alerts.", ephemeral=True)

    @app_commands.command(name="prestige_status", description="Show prestige recipe cache/storage status")
    async def prestige_status(self, interaction: discord.Interaction):
        meta = self.bot.cache_manager.get_prestige_meta()
        cached_recipe_count = sum(len(r) for r in self.bot.cache_manager.api_prestige_recipes.values())

        last_attempt_start = meta.get("last_attempt_start")
        last_success = meta.get("last_success")
        saved_recipe_count = meta.get("recipe_count")

        embed = discord.Embed(
            title="Prestige Recipe Status",
            color=discord.Color.blue()
        )
        embed.add_field(name="Recipes currently in memory", value=str(cached_recipe_count), inline=False)
        embed.add_field(name="Last successful rebuild", value=str(last_success or "Never recorded"), inline=False)
        embed.add_field(name="Recipes at last successful rebuild",
                        value=str(saved_recipe_count if saved_recipe_count is not None else "Unknown"), inline=False)
        embed.add_field(name="Last rebuild attempt started", value=str(last_attempt_start or "Never recorded"),
                        inline=False)

        # Warn if the most recent attempt is newer than the most recent success -
        # that means a regen was started but never finished (e.g. bot was
        # restarted mid-build), so the data on disk/in-memory is stale.
        if last_attempt_start and (not last_success or last_attempt_start > last_success):
            embed.color = discord.Color.orange()
            embed.add_field(
                name="⚠️ Warning",
                value=(
                    "The last rebuild attempt appears to have never completed "
                    "(likely interrupted by a bot restart). The recipes shown above "
                    "are from an earlier, older rebuild. Try running /regen_prestige again."
                ),
                inline=False
            )

        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="leave_server", description="[Developer only] Leave a server.")
    @app_commands.guilds(discord.Object(id=DEV_GUILD_ID))
    @app_commands.describe(server_id="The ID of the server to leave")
    async def leave_server(self, interaction: discord.Interaction, server_id: str):
        if interaction.user.id != 210545386580869121:
            await interaction.response.send_message("❌ You do not have permission to use this command.", ephemeral=True)
            return

        try:
            server_id_int = int(server_id)
        except ValueError:
            await interaction.response.send_message(f"❌ Invalid server ID: `{server_id}`", ephemeral=True)
            return

        guild = self.bot.get_guild(server_id_int)
        if guild is None:
            await interaction.response.send_message(
                f"❌ No guild found with ID `{server_id_int}`. Either the bot isn't in that server, or the ID is wrong.",
                ephemeral=True)
            return

        guild_name = guild.name
        await interaction.response.defer(ephemeral=True)
        try:
            await guild.leave()
            await interaction.followup.send(f"✅ Successfully left **{guild_name}** (ID: `{server_id_int}`).",
                                            ephemeral=True)
            self.bot.logger.info(f"Developer requested bot leave guild '{guild_name}' (ID: {server_id_int}).")
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to leave **{guild_name}**: {str(e)}", ephemeral=True)
            self.bot.logger.error(f"Failed to leave guild {server_id_int}: {e}")

