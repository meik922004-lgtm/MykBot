import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from Database import db
from utils.checks import BOT_OWNER_IDS

sentinel_events_col = db["sentinel_events"]

HIGH_PRIORITY_SOC_IDS = {
    4720: "New Local User Account Created",
    4728: "User Added to Security-Enabled Global Group",
    7045: "New Windows Service Installed",
    4104: "Suspicious PowerShell Script Block Executed",
    1102: "Windows Security Audit Log Cleared",
}

# Built-in deterministic MITRE ATT&CK & Remediation Knowledge Base (Zero AI API needed)
TRIAGE_PLAYBOOKS: dict[str, str] = {
    # --- SOC PLAYBOOKS ---
    "SOC:4625": (
        "• **MITRE ATT&CK:** `T1110` (Brute Force)\n"
        "• **Impact:** Repeated failed logon attempts detected; high risk of password guessing.\n"
        "• **Remediation:** Verify user activity and block offending IP if external:\n"
        "`New-NetFirewallRule -DisplayName \"Block_BruteForce\" -Direction Inbound -RemoteAddress <IP> -Action Block`"
    ),
    "SOC:4624": (
        "• **MITRE ATT&CK:** `T1078` (Valid Accounts) / `T1021.001` (RDP)\n"
        "• **Impact:** Remote or network logon session established on host.\n"
        "• **Remediation:** Check active sessions via `qwinsta` and terminate unauthorized ones with `logoff <ID>`."
    ),
    "SOC:4720": (
        "• **MITRE ATT&CK:** `T1136.001` (Create Account: Local Account)\n"
        "• **Impact:** New local user created — common persistence technique.\n"
        "• **Remediation:** Inspect account and disable immediately if unauthorized:\n"
        "`Disable-LocalUser -Name \"<Username>\"`"
    ),
    "SOC:4728": (
        "• **MITRE ATT&CK:** `T1098` (Account Manipulation)\n"
        "• **Impact:** Account added to privileged security group.\n"
        "• **Remediation:** Audit members via `Get-LocalGroupMember -Group \"Administrators\"` and remove unauthorized users."
    ),
    "SOC:7045": (
        "• **MITRE ATT&CK:** `T1543.003` (Windows Service Persistence)\n"
        "• **Impact:** New background service installed with high privileges.\n"
        "• **Remediation:** Inspect binary path via `Get-CimInstance Win32_Service | Select Name, PathName, State`."
    ),
    "SOC:4104": (
        "• **MITRE ATT&CK:** `T1059.001` (PowerShell Execution)\n"
        "• **Impact:** PowerShell script block logged; check for encoded or obfuscated commands.\n"
        "• **Remediation:** Review full script block in Event Viewer (`PowerShell/Operational`) and isolate host if malicious."
    ),
    "SOC:1102": (
        "• **MITRE ATT&CK:** `T1070.001` (Clear Windows Event Logs)\n"
        "• **Impact:** CRITICAL defense evasion — Security audit trail was wiped.\n"
        "• **Remediation:** Immediately inspect recent `4624` logon sessions and treat host as potentially compromised."
    ),
    # --- NOC PLAYBOOKS ---
    "NOC:outage_alert": (
        "• **Root Cause:** 3 consecutive connectivity probes failed (Flapping suppressed).\n"
        "• **Impact:** Host or branch network lost upstream connectivity.\n"
        "• **Remediation:** Run `tracert 1.1.1.1` to isolate LAN Router vs ISP fault; restart gateway if local."
    ),
    "NOC:outage_resolved": (
        "• **Root Cause:** Network path recovered automatically.\n"
        "• **Impact:** Connectivity restored.\n"
        "• **Remediation:** Verify critical applications/tunnels reconnected cleanly."
    ),
    "NOC:tcp_port_down": (
        "• **Root Cause:** Target TCP port refused connection or timed out.\n"
        "• **Impact:** Application service unreachable.\n"
        "• **Remediation:** Run `Test-NetConnection -ComputerName <IP> -Port <Port>` and restart the target service."
    ),
    "NOC:ssl_expiring": (
        "• **Root Cause:** TLS/SSL certificate has less than 14 days remaining.\n"
        "• **Impact:** Imminent HTTPS browser warnings or API failures.\n"
        "• **Remediation:** Renew SSL certificate immediately via hosting panel or Certbot."
    ),
    # --- NETWORK ADMIN PLAYBOOKS ---
    "NETADMIN:arp_spoof_suspect": (
        "• **Threat / MITRE:** `T1557.002` (ARP Cache Poisoning / MITM) or IP conflict.\n"
        "• **Impact:** Traffic interception or intermittent LAN disconnects.\n"
        "• **Remediation:** Inspect `arp -a`, flush cache with `arp -d *`, and trace the duplicate MAC port on the switch."
    ),
    "NETADMIN:rogue_device": (
        "• **Threat:** Unrecognized MAC address joined the local subnet.\n"
        "• **Impact:** Unauthorized device on internal LAN.\n"
        "• **Remediation:** Check MAC vendor OUI and block the MAC on your router/DHCP server if unapproved."
    ),
    # --- IT HELP DESK PLAYBOOKS ---
    "HELPDESK:disk_critical": (
        "• **Root Cause:** Drive C: remains >= 90% full after automated `%TEMP%` cleanup.\n"
        "• **Impact:** System slowdown and failed Windows updates.\n"
        "• **Remediation:** Run `cleanmgr` or clear `C:\\Windows\\SoftwareDistribution\\Download`."
    ),
    "HELPDESK:service_failed": (
        "• **Root Cause:** Automatic Windows service stopped and failed L1 auto-restart.\n"
        "• **Impact:** Dependent feature (Printing/Wi-Fi) unavailable.\n"
        "• **Remediation:** Inspect service dependencies in `services.msc` and run `sfc /scannow` if corrupted."
    ),
    "HELPDESK:high_ram": (
        "• **Root Cause:** Memory usage exceeded 90% threshold.\n"
        "• **Impact:** Severe UI lag or application crashes.\n"
        "• **Remediation:** Review top memory processes in telemetry snippet and close leaking apps."
    ),
    "HELPDESK:pending_reboot": (
        "• **Root Cause:** System uptime exceeded 14 days without restart.\n"
        "• **Impact:** Pending OS security patches remain unapplied.\n"
        "• **Remediation:** Schedule a clean reboot via `shutdown /r /t 0`."
    ),
}


class SentinelOpsCog(commands.Cog):
    """Unified 24/7 SOC, NOC, Network Admin & IT Help Desk Triage Engine (Zero-AI Rule Engine)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        if not self.triage_loop.is_running():
            self.triage_loop.start()

    async def cog_unload(self):
        if self.triage_loop.is_running():
            self.triage_loop.cancel()

    @staticmethod
    def _get_rule_triage(domain: str, identifier: str) -> str:
        """Return deterministic MITRE ATT&CK / RCA guidance without external AI APIs."""
        key = f"{domain}:{identifier}"
        return TRIAGE_PLAYBOOKS.get(
            key,
            "• **Analysis:** Operational anomaly recorded by Sentinel Agent.\n"
            "• **Remediation:** Review raw telemetry snippet below and verify host state.",
        )

    async def _send_owner_dm(self, embed: discord.Embed):
        for owner_id in BOT_OWNER_IDS:
            user = self.bot.get_user(owner_id)
            if user is None:
                try:
                    user = await self.bot.fetch_user(owner_id)
                except discord.HTTPException:
                    continue
            try:
                await user.send(embed=embed)
            except discord.HTTPException:
                pass

    @tasks.loop(seconds=20)
    async def triage_loop(self):
        """Poll unprocessed telemetry, correlate brute-force attacks, and dispatch DM alerts."""
        cursor = sentinel_events_col.find({"processed": False}).sort("created_at", 1).limit(50)
        batch = await cursor.to_list(length=50)
        if not batch:
            return

        processed_ids = [doc["_id"] for doc in batch]
        await sentinel_events_col.update_many(
            {"_id": {"$in": processed_ids}},
            {"$set": {"processed": True}},
        )

        failed_logons_by_host: dict[str, list[dict]] = defaultdict(list)

        for ev in batch:
            domain = ev.get("domain", "OPS")
            host = ev.get("host", "Unknown-Host")
            ev_type = ev.get("type", "")
            details = ev.get("details", {})

            if domain == "SOC" and ev_type == "win_event":
                eid = ev.get("event_id")
                if eid == 4625:
                    failed_logons_by_host[host].append(details)
                    continue
                elif eid == 4624:
                    src_ip = details.get("IpAddress", "Unknown")
                    user_name = details.get("TargetUserName", "Unknown")
                    logon_type = details.get("LogonType", "?")
                    summary = f"Remote/Network Logon (Type {logon_type}) by `{user_name}` from `{src_ip}`"
                    await self._dispatch_alert("SOC", "MEDIUM", host, "4624", summary, details)
                elif eid in HIGH_PRIORITY_SOC_IDS:
                    summary = f"Event {eid}: {HIGH_PRIORITY_SOC_IDS[eid]}"
                    await self._dispatch_alert("SOC", "HIGH", host, str(eid), summary, details)

            elif domain in ("NOC", "NETADMIN", "HELPDESK"):
                severity = ev.get("severity", "MEDIUM")
                summary = ev.get("summary", "Operational alert triggered.")
                await self._dispatch_alert(domain, severity, host, ev_type, summary, details)

        # Stateful Brute-Force Correlation (>= 5 failed logons in 2-minute window)
        two_mins_ago = datetime.now(timezone.utc) - timedelta(minutes=2)
        for host, recent_batch in failed_logons_by_host.items():
            recent_count = await sentinel_events_col.count_documents({
                "host": host,
                "domain": "SOC",
                "event_id": 4625,
                "created_at": {"$gte": two_mins_ago},
            })
            if recent_count >= 5:
                sample = recent_batch[-1]
                summary = f"Brute-Force Attack Suspected: {recent_count} failed logons in 2m on `{host}`"
                await self._dispatch_alert("SOC", "HIGH", host, "4625", summary, sample)

    async def _dispatch_alert(
        self,
        domain: str,
        severity: str,
        host: str,
        identifier: str,
        summary: str,
        details: dict,
    ):
        color_map = {"HIGH": 0xE74C3C, "MEDIUM": 0xF39C12, "LOW": 0x3498DB, "INFO": 0x2ECC71}
        triage_notes = self._get_rule_triage(domain, identifier)

        embed = discord.Embed(
            title=f"🛡️ [{domain}] {severity} Alert — {host}",
            description=f"**Event:** {summary}",
            color=color_map.get(severity, 0x95A5A6),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="📘 Playbook Triage & Remediation", value=triage_notes[:1024], inline=False)
        embed.add_field(
            name="📋 Raw Telemetry Snippet",
            value=f"```json\n{json.dumps(details, indent=2, ensure_ascii=False)[:900]}\n```",
            inline=False,
        )
        embed.set_footer(text="MyK Sentinel 24/7 Autonomous Ops (Rule Engine)")
        await self._send_owner_dm(embed)

    @triage_loop.before_loop
    async def before_triage_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(SentinelOpsCog(bot))