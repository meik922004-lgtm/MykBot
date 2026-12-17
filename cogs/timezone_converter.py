import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from Database import players_col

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


class TimezoneConverterCog(commands.Cog):
    """Display a user-inputted time using Discord's dynamic local timestamps."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="time",
        description="Post a time that automatically converts to everyone's local timezone.",
    )
    @app_commands.describe(
        time_input="Enter time in HH:MM (24h) or AM/PM format (e.g., 21:30, 9:30pm, 8am).",
        note="Optional label for the event or party (e.g., Holy Beast Run).",
    )
    async def time_cmd(
        self,
        interaction: discord.Interaction,
        time_input: str,
        note: Optional[str] = None,
    ):
        parsed = parse_user_time(time_input)
        if not parsed:
            return await interaction.response.send_message(
                "❌ Invalid time format! Please use `HH:MM` (24h) or `AM/PM`.\n"
                "**Examples:** `21:30`, `09:00`, `9:30pm`, `8am`",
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
        target_utc = target_local.astimezone(timezone.utc)
        unix_ts = int(target_utc.timestamp())

        title = f"🕒 {note}" if note else "🕒 Local Time"
        embed = discord.Embed(
            title=title,
            description=(
                f"# <t:{unix_ts}:t>\n"
                f"**📅 <t:{unix_ts}:D>**  •  <t:{unix_ts}:R>\n\n"
                f"*Auto-converted to **your** device's timezone*"
            ),
            color=discord.Color.from_rgb(88, 101, 242),
        )
        embed.set_footer(
            text=(
                f"Set by {caller_ign} ({caller_tz_label}: "
                f"{target_local.strftime('%H:%M')} / {target_local.strftime('%I:%M %p').lstrip('0')})"
            )
        )

        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(TimezoneConverterCog(bot))