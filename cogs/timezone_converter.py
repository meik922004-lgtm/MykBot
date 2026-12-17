import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from Database import players_col

# Hỗ trợ định dạng 24h (14:30, 9:05) và 12h (2:30pm, 9am, 12:15 AM)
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
        else:  # pm
            hour = 12 if hour == 12 else hour + 12
    else:
        if not (0 <= hour <= 23):
            return None

    return hour, minute


class TimezoneConverterCog(commands.Cog):
    """Convert user-inputted time across all saved player timezones."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="time",
        description="Convert a time (HH:MM or AM/PM) to everyone's local timezone.",
    )
    @app_commands.describe(
        time_input="Enter time in HH:MM (24h) or AM/PM format (e.g., 21:30, 9:30pm, 8am).",
        note="Optional label for the event/party (e.g., Holy Beast Run).",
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

        # Lấy múi giờ của người gõ lệnh từ collection `players`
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

        # Chuyển giờ người dùng nhập sang datetime UTC
        hour, minute = parsed
        caller_tz = timezone(timedelta(hours=caller_offset))
        now_local = datetime.now(caller_tz)
        target_local = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        target_utc = target_local.astimezone(timezone.utc)
        unix_ts = int(target_utc.timestamp())

        # Truy vấn toàn bộ múi giờ đã lưu của các thành viên trong server hiện tại
        member_ids = (
            [m.id for m in interaction.guild.members if not m.bot]
            if interaction.guild
            else [interaction.user.id]
        )
        query = {"tz_offset": {"$exists": True, "$ne": None}}
        if member_ids:
            query["user_id"] = {"$in": member_ids}

        tz_groups: dict[float, list[str]] = {}
        tz_labels: dict[float, str] = {}

        async for doc in players_col.find(
            query, {"user_id": 1, "ign": 1, "tz_offset": 1, "timezone": 1}
        ):
            try:
                offset = float(doc["tz_offset"])
            except (TypeError, ValueError):
                continue

            display_name = doc.get("ign")
            if not display_name or display_name == "Not Set":
                member = interaction.guild.get_member(doc["user_id"]) if interaction.guild else None
                display_name = member.display_name if member else f"<@{doc['user_id']}>"

            tz_groups.setdefault(offset, []).append(display_name)
            if offset not in tz_labels:
                tz_labels[offset] = doc.get("timezone") or f"UTC{offset:+g}"

        # Sắp xếp các khu vực theo thứ tự múi giờ tăng dần
        lines = []
        for offset in sorted(tz_groups.keys()):
            local_dt = target_utc.astimezone(timezone(timedelta(hours=offset)))
            time_24 = local_dt.strftime("%H:%M")
            time_12 = local_dt.strftime("%I:%M %p").lstrip("0")
            day_diff = (local_dt.date() - target_local.date()).days
            day_tag = " `(+1d)`" if day_diff > 0 else (" `(-1d)`" if day_diff < 0 else "")

            names_str = ", ".join(tz_groups[offset][:8])
            if len(tz_groups[offset]) > 8:
                names_str += f" (+{len(tz_groups[offset]) - 8} more)"

            label = tz_labels[offset]
            lines.append(f"**{label}** — `{time_24}` / `{time_12}`{day_tag}\n└ {names_str}")

        title = f"🕒 Time Conversion: {note}" if note else "🕒 World Time Conversion"
        embed = discord.Embed(
            title=title,
            description=(
                f"**{caller_ign}** ({caller_tz_label}) set: "
                f"`{target_local.strftime('%H:%M')}` (`{target_local.strftime('%I:%M %p').lstrip('0')}`)\n"
                f"**Your Local Time:** <t:{unix_ts}:F> (<t:{unix_ts}:R>)"
            ),
            color=discord.Color.blue(),
            timestamp=target_utc,
        )

        if lines:
            embed.add_field(
                name="🌍 Converted by Member Timezones",
                value="\n".join(lines)[:1024],
                inline=False,
            )
        else:
            embed.add_field(
                name="🌍 Converted by Member Timezones",
                value="No other members in this server have saved their timezone yet.",
                inline=False,
            )

        embed.set_footer(text="Set your timezone via /menu → Profile & Timezone")
        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(TimezoneConverterCog(bot))