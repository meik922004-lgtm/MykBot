import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from Database import db, players_col

logger = logging.getLogger("MyKBot.Timezone")

TARGET_PING_ROLE_NAME = "RKDX addict"
REMIND_BEFORE_MINUTES = 5
MAX_LATE_GRACE_MINUTES = 10

time_reminders_col = db["time_reminders"]

TIME_PATTERN = re.compile(
    r"^\s*(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?\s*$",
    re.IGNORECASE,
)


def parse_user_time(time_str: str) -> Optional[tuple[int, int]]:
    """Parse 'HH:MM', 'HH:MM AM/PM', or 'H AM/PM' into 24-hour (hour, minute)."""
    match = TIME_PATTERN.match(time_str)
    if not match:
        return None

    hour = int(match.group("hour"))
    minute = int(match.group("minute")) if match.group("minute") else 0
    ampm = match.group("ampm")

    if not (0 <= minute <= 59):
        return None

    if ampm:
        ampm = ampm.lower()
        if not (1 <= hour <= 12):
            return None
        if ampm == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if not (0 <= hour <= 23):
            return None

    return hour, minute


class QuickTimeModal(discord.ui.Modal, title="🕒 Set a Local Time"):
    """Simple form so users don't have to retype /time."""

    time_input = discord.ui.TextInput(
        label="Time (e.g., 21:30, 9:30pm, 8am)",
        placeholder="21:30 or 9:30pm",
        required=True,
        max_length=15,
    )
    note_input = discord.ui.TextInput(
        label="Event / Note (optional)",
        placeholder="e.g., Holy Beast Run",
        required=False,
        max_length=80,
    )

    def __init__(self, cog: "TimezoneConverterCog"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.handle_time_request(
            interaction=interaction,
            time_input=self.time_input.value.strip(),
            note=self.note_input.value.strip() or None,
            ping_rkdx=False,
        )


class TimePostActionView(discord.ui.View):
    """Persistent 1-click button under each /time post."""

    def __init__(self, cog: "TimezoneConverterCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Set Another Time",
        emoji="🕒",
        style=discord.ButtonStyle.secondary,
        custom_id="myk_time_set_another_v1",
    )
    async def set_another_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.send_modal(QuickTimeModal(self.cog))


class TimezoneConverterCog(commands.Cog):
    """Display a user-inputted time using Discord's dynamic local timestamps and schedule 5-min alerts."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        try:
            await time_reminders_col.create_index("expire_at", expireAfterSeconds=0)
        except Exception as exc:
            logger.warning("[Timezone] Could not ensure TTL index: %s", exc)

        if not getattr(self.bot, "_time_post_view_registered", False):
            self.bot.add_view(TimePostActionView(self))
            self.bot._time_post_view_registered = True

        if not self.check_time_reminders.is_running():
            self.check_time_reminders.start()

    async def cog_unload(self):
        if self.check_time_reminders.is_running():
            self.check_time_reminders.cancel()

    async def _resolve_channel(self, channel_id: int) -> Optional[discord.abc.Messageable]:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("[Timezone] Cannot resolve channel %s: %s", channel_id, exc)
                return None

        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    @tasks.loop(seconds=30)
    async def check_time_reminders(self):
        now_utc = datetime.now(timezone.utc)
        now_unix = int(now_utc.timestamp())

        while True:
            doc = await time_reminders_col.find_one_and_update(
                {"sent": False, "remind_at": {"$lte": now_utc}},
                {"$set": {"sent": True, "processing_at": now_utc}},
            )
            if not doc:
                break

            unix_ts = int(doc["target_unix"])
            if now_unix > unix_ts + (MAX_LATE_GRACE_MINUTES * 60):
                await time_reminders_col.update_one(
                    {"_id": doc["_id"]}, {"$set": {"status": "expired"}}
                )
                continue

            channel = await self._resolve_channel(int(doc["channel_id"]))
            if channel is None:
                await time_reminders_col.update_one(
                    {"_id": doc["_id"]}, {"$set": {"status": "channel_missing"}}
                )
                continue

            guild = channel.guild
            role = guild.get_role(int(doc["role_id"])) if guild and doc.get("role_id") else None
            if role is None and guild:
                role = discord.utils.find(
                    lambda r: r.name.lower() == TARGET_PING_ROLE_NAME.lower(),
                    guild.roles,
                )

            note = doc.get("note")
            caller_ign = doc.get("caller_ign", "Someone")
            label = f"**{note}**" if note else "the scheduled time"
            mention = role.mention if role else f"@{TARGET_PING_ROLE_NAME}"
            allowed = (
                discord.AllowedMentions(roles=[role])
                if role
                else discord.AllowedMentions.none()
            )

            embed = discord.Embed(
                title="⏰ 5-Minute Reminder!" if now_unix < unix_ts else "⏰ Starting Now!",
                description=(
                    f"# <t:{unix_ts}:t>\n"
                    f"Get ready! {label} starts <t:{unix_ts}:R>."
                ),
                color=discord.Color.orange(),
            )
            embed.set_footer(text=f"Scheduled by {caller_ign}")

            try:
                await channel.send(
                    content=mention,
                    embed=embed,
                    allowed_mentions=allowed,
                )
                await time_reminders_col.update_one(
                    {"_id": doc["_id"]}, {"$set": {"status": "sent"}}
                )
            except discord.Forbidden:
                await time_reminders_col.update_one(
                    {"_id": doc["_id"]}, {"$set": {"status": "forbidden"}}
                )
            except discord.HTTPException as exc:
                logger.warning("[Timezone] HTTP error sending reminder %s: %s", doc["_id"], exc)
                retry_count = int(doc.get("retry_count", 0))
                if retry_count < 2:
                    await time_reminders_col.update_one(
                        {"_id": doc["_id"]},
                        {"$set": {"sent": False, "retry_count": retry_count + 1}},
                    )
                else:
                    await time_reminders_col.update_one(
                        {"_id": doc["_id"]}, {"$set": {"status": "failed_http"}}
                    )

    @check_time_reminders.before_loop
    async def _before_check_reminders(self):
        await self.bot.wait_until_ready()

    async def handle_time_request(
        self,
        interaction: discord.Interaction,
        time_input: str,
        note: Optional[str] = None,
        ping_rkdx: bool = False,
    ):
        parsed = parse_user_time(time_input)
        if not parsed:
            return await interaction.response.send_message(
                "❌ Invalid time format! Please use `HH:MM` or `AM/PM`.\n"
                "**Examples:** `21:30`, `9:30pm`, `8am`",
                ephemeral=True,
            )

        caller_doc = await players_col.find_one(
            {"user_id": interaction.user.id},
            {"tz_offset": 1, "timezone": 1, "ign": 1},
        )
        if not caller_doc or caller_doc.get("tz_offset") is None:
            return await interaction.response.send_message(
                "⚠️ You haven't set your timezone yet!\n"
                "Please open `/menu` → **Profile & Timezone** → **Change Timezone** first.",
                ephemeral=True,
            )

        caller_offset = float(caller_doc["tz_offset"])
        caller_tz_label = caller_doc.get("timezone") or f"UTC{caller_offset:+g}"
        caller_ign = caller_doc.get("ign") or interaction.user.display_name

        hour, minute = parsed
        caller_tz = timezone(timedelta(hours=caller_offset))
        now_local = datetime.now(caller_tz)
        target_local = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)

        rolled_to_tomorrow = False
        if ping_rkdx and target_local <= now_local:
            target_local += timedelta(days=1)
            rolled_to_tomorrow = True

        target_utc = target_local.astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)
        unix_ts = int(target_utc.timestamp())

        title = f"🕒 {note}" if note else "🕒 Local Time"
        day_hint = " *(Tomorrow)*" if rolled_to_tomorrow else ""
        description_lines = [
            f"# <t:{unix_ts}:t>",
            f"**📅 <t:{unix_ts}:D>{day_hint}**  •  <t:{unix_ts}:R>",
            "",
            "*Auto-converted to **your** device's timezone*",
        ]

        content = None
        allowed_mentions = discord.AllowedMentions.none()

        if ping_rkdx:
            if not interaction.guild or not interaction.channel:
                return await interaction.response.send_message(
                    "⚠️ `ping_rkdx` can only be used inside a server channel.",
                    ephemeral=True,
                )

            perms = interaction.channel.permissions_for(interaction.guild.me)
            if not perms.send_messages or not perms.embed_links:
                return await interaction.response.send_message(
                    "⚠️ I need **Send Messages** and **Embed Links** permission in this channel.",
                    ephemeral=True,
                )

            role = discord.utils.find(
                lambda r: r.name.lower() == TARGET_PING_ROLE_NAME.lower(),
                interaction.guild.roles,
            )
            if not role:
                return await interaction.response.send_message(
                    f"⚠️ Could not find the **{TARGET_PING_ROLE_NAME}** role in this server.",
                    ephemeral=True,
                )

            remind_at = target_utc - timedelta(minutes=REMIND_BEFORE_MINUTES)
            if remind_at <= now_utc:
                content = role.mention
                allowed_mentions = discord.AllowedMentions(roles=[role])
                description_lines.append(
                    f"🔔 Pinged **@{TARGET_PING_ROLE_NAME}** (starting soon!)."
                )
            else:
                await time_reminders_col.insert_one(
                    {
                        "channel_id": interaction.channel_id,
                        "guild_id": interaction.guild_id,
                        "role_id": role.id,
                        "target_unix": unix_ts,
                        "remind_at": remind_at,
                        "note": note,
                        "caller_ign": caller_ign,
                        "sent": False,
                        "retry_count": 0,
                        "expire_at": target_utc + timedelta(days=1),
                    }
                )
                description_lines.append(
                    f"🔔 Will ping **@{TARGET_PING_ROLE_NAME}** 5 mins before (<t:{int(remind_at.timestamp())}:t>)."
                )

        embed = discord.Embed(
            title=title,
            description="\n".join(description_lines),
            color=discord.Color.from_rgb(88, 101, 242),
        )
        embed.set_footer(
            text=(
                f"Set by {caller_ign} ({caller_tz_label}: "
                f"{target_local.strftime('%H:%M')} / {target_local.strftime('%I:%M %p').lstrip('0')})"
            )
        )

        await interaction.response.send_message(
            content=content,
            embed=embed,
            view=TimePostActionView(self),
            allowed_mentions=allowed_mentions,
        )

    @app_commands.command(
        name="time",
        description="Post a time that automatically converts to everyone's local timezone.",
    )
    @app_commands.describe(
        time_input="Enter time in HH:MM (24h) or AM/PM format (e.g., 21:30, 9:30pm, 8am).",
        note="Optional label for the event or party (e.g., Holy Beast Run).",
        ping_rkdx="Ping @RKDX addict 5 minutes before this time (default: False).",
    )
    async def time_cmd(
        self,
        interaction: discord.Interaction,
        time_input: str,
        note: Optional[str] = None,
        ping_rkdx: bool = False,
    ):
        await self.handle_time_request(
            interaction=interaction,
            time_input=time_input,
            note=note,
            ping_rkdx=ping_rkdx,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(TimezoneConverterCog(bot))
