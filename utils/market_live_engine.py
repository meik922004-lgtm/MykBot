import asyncio
import json
import logging
import os
import random
import re
import statistics
import time
from collections import OrderedDict
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Optional

import aiohttp
import discord
from discord.ext import tasks

from Database import db
from utils.checks import check_is_owner

logger = logging.getLogger("MyKBot.MarketLive")

# MongoDB collections in database0
market_history_col = db["market_history"]
shop_subscriptions_col = db["shop_subscriptions"]
user_slots_col = db["user_slots"]

# Discord Gateway & source channels (configured via environment variables)
DISCORD_GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"
DISCORD_API_BASE = "https://discord.com/api/v10"
SHOP_OPEN_CHANNEL_ID = int(os.getenv("DMW_SHOP_OPEN_CHANNEL_ID", "1371914477070712900"))
SHOP_SOLD_CHANNEL_ID = int(os.getenv("DMW_SHOP_SOLD_CHANNEL_ID", "1468567492267081789"))
DONNY_BOT_ID = int(os.getenv("DMW_DONNY_BOT_ID", "0"))
DONNY_DM_CHANNEL_ID = int(os.getenv("DMW_DONNY_DM_CHANNEL_ID", "0"))
# Anomaly detection & RAM-safe cache limits (Render Free tier)
WHALE_SPIKE_RATIO = 1.35          # +35% sold price above 7-day normal price
DUMP_DROP_RATIO = 0.70            # -30% listing price below 7-day normal price
MIN_ANOMALY_PRICE = 100_000       # Ignore cheap items under 100M (100,000 Bits)
MIN_HISTORY_SAMPLES = 5           # Minimum 7-day data points to prevent noise
ALERT_COOLDOWN_SECONDS = 12 * 3600
MAX_ALERT_CACHE_SIZE = 200
MAX_AUG_DEDUP_CACHE_SIZE = 300

# Donny DM enrichment rate-limit & cache settings
STOREITEM_CACHE_TTL = 60.0        # Reuse .storeitem query results within 60s for Quick Search
STOREITEM_MIN_INTERVAL = 4.0      # Minimum delay between DM commands to Donny
STOREITEM_MULTI_MSG_WINDOW = 2.0  # Collect multi-part Donny DM replies for 2.0s

# Daily Market Digest schedule: 21:00 Vietnam Time (UTC+7) == 14:00 UTC
DIGEST_TIME_UTC = dt_time(hour=14, minute=0, second=0)

# Precompiled regex patterns matching DMW shop & Donny .storeitem tables
SHOP_HEADER_PATTERN = re.compile(r"Shop Name:\s*(.*)\nOwner:\s*(.*)\nMap:\s*(.*)")
SHOP_ITEM_PATTERN = re.compile(r"\|\s*([^|]+?)\s*\|\s*([\d,]+)\s*\|\s*([\d,]+)\s*\|")
STOREITEM_ROW_PATTERN = re.compile(
    r"\|\s*(.+?)\s*\|\s*([\d,]+)\s*\|\s*([\d,]+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|",
    re.DOTALL,
)
AUGMENT_META_PATTERN = re.compile(
    r"\[([A-Za-z]{2,4})\]\s*Augment.*?\[Slot\s*(\d)\]",
    re.IGNORECASE,
)

STAT_ALIASES: dict[str, str | tuple[str, ...]] = {
    "at": "attack",
    "atk": "attack",
    "att": "attack",  # Prevent matching 'Attribute' on elemental lines
    "hp": "hp",
    "sk": "skill",
    "skill": "skill",
    "cd": "crit",
    "ct": "crit",
    "crit": "crit",
    "de": "defense",
    "def": "defense",
    "ds": "ds",
    "ht": "hit rate",
    "hit": "hit rate",
    "bl": "block",
    "ev": "evade",
    "ss": "skill",
    # Element / Attribute aliases
    "ele": "attribute",
    "element": "attribute",
    "attr": "attribute",
    "fire": "fire",
    "wood": "wood",
    "water": "water",
    "ice": "ice",
    "wind": "wind",
    "steel": "steel",
    "light": "light",
    "dark": ("dark", "pitch black"),
    "pb": ("dark", "pitch black"),
    "pitch black": ("dark", "pitch black"),
    "earth": ("land", "earth"),
    "land": ("land", "earth"),
    "thunder": ("thunder", "lightning"),
    "lightning": ("thunder", "lightning"),
    "elec": ("thunder", "lightning"),
}


def _normalize_stat_tokens(raw: str) -> tuple[str, ...]:
    cleaned = raw.strip().lower()
    if not cleaned:
        return ()
    mapped = STAT_ALIASES.get(cleaned, cleaned)
    return mapped if isinstance(mapped, tuple) else (mapped,)


def parse_price_input(raw: str) -> int:
    """Convert user input like '50T', '200M', or '50000000' into raw DMW Bits."""
    text = raw.strip().upper().replace(",", "").replace(" ", "")
    if not text:
        return 0
    try:
        if text.endswith("T"):
            return int(float(text[:-1]) * 1_000_000)
        if text.endswith("M"):
            return int(float(text[:-1]) * 1_000)
        if text.endswith("B"):
            return int(float(text[:-1]))
        return int(float(text))
    except ValueError:
        return 0


def _split_name_and_stats(raw_item_text: str) -> tuple[str, str]:
    """Separate base item name (for clean chart history) from detailed stats after ' - '."""
    cleaned = re.sub(r"\s+", " ", raw_item_text).strip()
    if " - " in cleaned:
        base_name, stats = cleaned.split(" - ", 1)
        return base_name.strip(), stats.strip()
    return cleaned, ""


def _needs_stat_enrichment(item_name: str) -> Optional[str]:
    """Return exact item name for Augment/Chipset so Donny returns a short, fast DM table."""
    cleaned = re.sub(r"\s+", " ", item_name).strip().lower()
    if "augment" in cleaned or "chipset" in cleaned:
        return cleaned
    return None


def parse_dmw_shop_message(content: str, update_type: str) -> Optional[dict[str, Any]]:
    """Parse DMW shop_open / shop_sold message text into a structured dictionary."""
    if not content:
        return None

    shop_match = SHOP_HEADER_PATTERN.search(content)
    if not shop_match:
        return None

    shop_name, owner, map_name = shop_match.groups()
    items: list[dict[str, Any]] = []

    for line in content.split("\n"):
        if "---" in line or ("Item" in line and "Cost" in line):
            continue
        match = SHOP_ITEM_PATTERN.search(line)
        if not match:
            continue

        base_name, stats = _split_name_and_stats(match.group(1))
        try:
            cost = int(match.group(2).replace(",", ""))
            quantity = int(match.group(3).replace(",", ""))
        except ValueError:
            continue

        if base_name and cost > 0:
            items.append({
                "item_name": base_name,
                "stats": stats,
                "cost": cost,
                "quantity": quantity,
            })

    if not items:
        return None

    return {
        "type": update_type,  # "open" or "sold"
        "shop_name": shop_name.strip(),
        "owner": owner.strip(),
        "map": map_name.strip(),
        "items": items,
    }


def parse_donny_storeitem_table(content: str) -> list[dict[str, Any]]:
    """
    Parse multi-line ASCII table returned by Donny's `.storeitem` command in DM.
    Handles both the first message (with header) and continuation messages (without header).
    Columns: | Item | Cost | Quantity | Shop Name | Owner | Map |
    """
    if not content or "|" not in content:
        return []

    cleaned_lines: list[str] = []
    for line in content.splitlines():
        stripped = line.strip().strip("`")
        if not stripped:
            continue
        # Skip separator lines like |---|---|
        if set(stripped.replace("|", "").replace("-", "").strip()) == set():
            continue
        # Skip table header lines
        if (
            stripped.startswith("| Item")
            or (stripped.startswith("| Cost") and "Quantity" in stripped)
            or (stripped.startswith("| Map") and stripped.endswith("|") and len(stripped) < 40)
        ):
            continue
        cleaned_lines.append(stripped)

    joined = " ".join(cleaned_lines)
    results: list[dict[str, Any]] = []

    for match in STOREITEM_ROW_PATTERN.finditer(joined):
        raw_item, cost_str, qty_str, shop_name, owner, map_name = match.groups()
        base_name, stats = _split_name_and_stats(raw_item)
        try:
            cost = int(cost_str.replace(",", ""))
            quantity = int(qty_str.replace(",", ""))
        except ValueError:
            continue

        results.append({
            "item_name": base_name,
            "stats": stats,
            "cost": cost,
            "quantity": quantity,
            "shop_name": re.sub(r"\s+", " ", shop_name).strip(),
            "owner": re.sub(r"\s+", " ", owner).strip(),
            "map": re.sub(r"\s+", " ", map_name).strip(),
        })

    return results


def parse_augment_details(item_name: str, stats_str: str) -> Optional[dict[str, Any]]:
    """Parse Augment set, slot, primary stat, and secondary stats from Donny's output."""
    meta = AUGMENT_META_PATTERN.search(item_name)
    if not meta:
        return None

    aug_set = meta.group(1).upper()
    slot = int(meta.group(2))

    primary = ""
    secondaries: list[str] = []

    if stats_str:
        tokens = [t.strip() for t in stats_str.split("•") if t.strip()]
        for tok in tokens:
            if tok.upper().startswith("DP "):
                continue
            if "increase" in tok.lower() or "+" not in tok:
                primary = tok
            else:
                secondaries.append(tok)

    return {
        "set": aug_set,
        "slot": slot,
        "primary": primary,
        "secondaries": secondaries,
    }


def _matches_augment_rule(aug: dict[str, Any], cost: float, rule: dict[str, Any]) -> bool:
    """Check whether a parsed Augment item satisfies all conditions of a filter or search rule."""
    # 1. Set filter (e.g. ["AT", "CD"]; empty means any)
    rule_sets = [s.upper() for s in rule.get("sets", []) if s]
    if rule_sets and aug["set"] not in rule_sets:
        return False

    # 2. Slot filter (e.g. [2, 4, 6]; empty means any)
    rule_slots = [int(s) for s in rule.get("slots", []) if str(s).isdigit()]
    if rule_slots and aug["slot"] not in rule_slots:
        return False

    # 3. Minimum number of secondary stat lines (e.g. >= 4 lines)
    min_sub_lines = int(rule.get("min_sub_lines", 0))
    if min_sub_lines > 0 and len(aug["secondaries"]) < min_sub_lines:
        return False

    # 4. Max price filter (optional)
    max_price = int(rule.get("max_price", 0))
    if max_price > 0 and cost > max_price:
        return False

    # 5. Primary stat filter (supports 'none'/'empty' for Augments without a Primary stat)
    raw_prim = str(rule.get("primary", "")).strip().lower()
    if raw_prim in ("none", "no", "empty"):
        if aug["primary"]:
            return False
    else:
        req_primary_opts = _normalize_stat_tokens(raw_prim)
        if req_primary_opts:
            prim_lower = aug["primary"].lower()
            if not prim_lower or not any(opt in prim_lower for opt in req_primary_opts):
                return False

    # 6. Secondary stats filter (supports duplicate lines & element aliases)
    raw_secs = [s.strip() for s in rule.get("secondaries", []) if s.strip()]
    if raw_secs:
        available = [s.lower() for s in aug["secondaries"]]
        for raw_req in raw_secs:
            req_opts = _normalize_stat_tokens(raw_req)
            matched_idx = next(
                (idx for idx, line in enumerate(available) if any(opt in line for opt in req_opts)),
                None,
            )
            if matched_idx is None:
                return False
            available.pop(matched_idx)  # Consume matched line so duplicates are enforced

    return True


class MarketLiveEngineMixin:
    """
    Mixin for ShopTracker providing:
    1. 24/7 Discord Gateway listener via pure aiohttp + automatic Donny DM `.storeitem` stats lookup.
    2. Real-time Augment Stat Sniper (Set, Slot, Primary, Secondary, Element, Min Lines, Max Price) via DM.
    3. On-Demand Quick Augment Search (queries live Donny DM with 24h DB fallback).
    4. Real-time Cheap Deal & Price Spike DM alerts with full item stats & DMW currency formatting.
    5. Automated Nightly Market Digest (24h summary) sent via DM to opted-in subscribers.
    """

    def _init_market_live_engine(self):
        self._gateway_task: Optional[asyncio.Task] = None
        self._market_alert_cooldowns: OrderedDict[str, float] = OrderedDict()
        self._aug_alert_dedup: OrderedDict[str, float] = OrderedDict()
        self._donny_bot_id: int = DONNY_BOT_ID
        self._donny_dm_channel_id: Optional[int] = None
        self._storeitem_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._active_storeitem_buffer: Optional[list[dict[str, Any]]] = None
        self._storeitem_first_msg_event: Optional[asyncio.Event] = None
        self._storeitem_lock = asyncio.Lock()
        self._last_storeitem_query_ts: float = 0.0
        self._donny_dm_channel_id: Optional[int] = DONNY_DM_CHANNEL_ID or None

    def _start_market_live_engine(self):
        if not self.daily_market_digest.is_running():
            self.daily_market_digest.start()

        clone_token = os.getenv("DMW_CLONE_TOKEN", "").strip()
        if clone_token and (self._gateway_task is None or self._gateway_task.done()):
            self._gateway_task = asyncio.create_task(
                self._run_clone_gateway_loop(clone_token),
                name="dmw_shop_gateway_listener",
            )
            logger.info("[MarketLive] 24/7 Gateway listener started.")
        elif not clone_token:
            logger.warning(
                "[MarketLive] DMW_CLONE_TOKEN is not set. "
                "Live 24/7 listener disabled (using bridge fallback only)."
            )

    def _stop_market_live_engine(self):
        if self.daily_market_digest.is_running():
            self.daily_market_digest.cancel()
        if self._gateway_task and not self._gateway_task.done():
            self._gateway_task.cancel()

    # =========================================================================
    # 1. 24/7 PURE-AIOHTTP DISCORD GATEWAY LISTENER + DONNY DM ENRICHMENT
    # =========================================================================

    async def _run_clone_gateway_loop(self, token: str):
        """Maintain a resilient WebSocket connection to Discord Gateway with auto-reconnect."""
        backoff = 5
        while not self.bot.is_closed():
            try:
                await self._connect_gateway_once(token)
                backoff = 5
            except asyncio.CancelledError:
                logger.info("[MarketLive] Gateway listener cancelled cleanly.")
                raise
            except Exception as exc:
                logger.warning(
                    "[MarketLive] Gateway disconnected (%s). Reconnecting in %ds...",
                    exc,
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _connect_gateway_once(self, token: str):
        seq: Optional[int] = None
        ack_received = True
        heartbeat_task: Optional[asyncio.Task] = None

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(
                DISCORD_GATEWAY_URL,
                max_msg_size=0,
                heartbeat=None,
            ) as ws:
                async def send_heartbeat_loop(interval_sec: float):
                    nonlocal ack_received
                    await asyncio.sleep(interval_sec * random.uniform(0.1, 0.5))
                    while not ws.closed:
                        if not ack_received:
                            logger.warning("[MarketLive] Missed Heartbeat ACK. Closing socket.")
                            await ws.close(code=4000)
                            return
                        ack_received = False
                        await ws.send_json({"op": 1, "d": seq})
                        await asyncio.sleep(interval_sec)

                try:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            payload = json.loads(msg.data)
                            op = payload.get("op")
                            event_type = payload.get("t")
                            data = payload.get("d")

                            if payload.get("s") is not None:
                                seq = payload["s"]

                            if op == 10:  # Hello
                                interval_ms = data["heartbeat_interval"]
                                heartbeat_task = asyncio.create_task(
                                    send_heartbeat_loop(interval_ms / 1000.0)
                                )
                                await ws.send_json({
                                    "op": 2,  # Identify
                                    "d": {
                                        "token": token,
                                        "capabilities": 16381,
                                        "properties": {
                                            "os": "Windows",
                                            "browser": "Chrome",
                                            "device": "",
                                        },
                                        "presence": {
                                            "status": "invisible",
                                            "since": 0,
                                            "activities": [],
                                            "afk": True,
                                        },
                                        "compress": False,
                                    },
                                })

                            elif op == 11:  # Heartbeat ACK
                                ack_received = True

                            elif op == 1:  # Immediate heartbeat request
                                await ws.send_json({"op": 1, "d": seq})

                            elif op in (7, 9):  # Reconnect / Invalid Session
                                logger.info("[MarketLive] Gateway requested reconnect (op=%s).", op)
                                await ws.close()
                                break

                            elif op == 0:  # Dispatch
                                if event_type == "READY":
                                    user = data.get("user", {})
                                    if not self._donny_dm_channel_id and self._donny_bot_id:
                                        for ch in data.get("private_channels", []):
                                            recipients = ch.get("recipients", [])
                                            if any(str(r.get("id")) == str(self._donny_bot_id) for r in recipients):
                                                self._donny_dm_channel_id = int(ch["id"])
                                                logger.warning("[MarketLive] Found existing Donny DM channel: %s", self._donny_dm_channel_id)
                                                break
                                    logger.info(
                                        "[MarketLive] Gateway READY as %s",
                                        user.get("username", "unknown"),
    )
                                elif event_type == "MESSAGE_CREATE":
                                    asyncio.create_task(self._on_gateway_message(data))

                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                finally:
                    if heartbeat_task and not heartbeat_task.done():
                        heartbeat_task.cancel()

    async def _on_gateway_message(self, data: dict[str, Any]):
        """Handle both public shop channels and Donny DM `.storeitem` responses."""
        try:
            channel_id = int(data.get("channel_id", 0))
        except (ValueError, TypeError):
            return

        author = data.get("author", {})
        try:
            author_id = int(author.get("id", 0))
        except (ValueError, TypeError):
            author_id = 0

        # Auto-learn Donny's Bot User ID from the openshop/sold channels
        if channel_id in (SHOP_OPEN_CHANNEL_ID, SHOP_SOLD_CHANNEL_ID) and author.get("bot") and author_id:
            if self._donny_bot_id == 0:
                self._donny_bot_id = author_id
                logger.warning("[MarketLive] Auto-detected Donny Bot ID: %s", author_id)

        # Capture Donny's DM response (supports multi-message replies)
        if (
            self._donny_dm_channel_id
            and channel_id == self._donny_dm_channel_id
            and author_id == self._donny_bot_id
        ):
            raw_content = data.get("content", "")
            parsed_rows = parse_donny_storeitem_table(raw_content)
            if not parsed_rows and raw_content:
                logger.warning("[MarketLive] Unparsed Donny DM reply: %s", raw_content[:180].replace("\n", " "))
            if parsed_rows and self._active_storeitem_buffer is not None:
                self._active_storeitem_buffer.extend(parsed_rows)
                if self._storeitem_first_msg_event and not self._storeitem_first_msg_event.is_set():
                    self._storeitem_first_msg_event.set()
            return

        if channel_id == SHOP_OPEN_CHANNEL_ID:
            update_type = "open"
        elif channel_id == SHOP_SOLD_CHANNEL_ID:
            update_type = "sold"
        else:
            return

        parsed = parse_dmw_shop_message(data.get("content", ""), update_type)
        if not parsed:
            return

        # Enrich Augment / Chipset listings with full stats via Donny DM before processing
        if update_type == "open":
            await self._enrich_shop_items_via_donny_dm(parsed)

        await self.process_live_shop_payload(parsed)

    async def _ensure_donny_dm_channel(self, session: aiohttp.ClientSession, token: str) -> Optional[int]:
        """Open or retrieve the DM channel ID between the clone account and Donny."""
        if self._donny_dm_channel_id:
            return self._donny_dm_channel_id
        if not self._donny_bot_id:
            return None

        headers = {"Authorization": token, "Content-Type": "application/json"}
        try:
            async with session.post(
                f"{DISCORD_API_BASE}/users/@me/channels",
                headers=headers,
                json={"recipient_id": str(self._donny_bot_id)},
                timeout=10,
            ) as resp:
                if resp.status in (200, 201):
                    body = await resp.json()
                    self._donny_dm_channel_id = int(body["id"])
                    return self._donny_dm_channel_id
                logger.warning("[MarketLive] Open Donny DM HTTP %s: %s", resp.status, (await resp.text())[:150])
        except Exception as exc:
            logger.warning("[MarketLive] Failed to open DM channel with Donny: %s", exc)
        return None

    async def _fetch_donny_dm_history_fallback(
        self,
        session: aiohttp.ClientSession,
        headers: dict[str, str],
        dm_channel_id: int,
        sent_msg_id: str,
    ) -> list[dict[str, Any]]:
        """REST fallback: read Donny's messages posted after `sent_msg_id` in DM."""
        try:
            async with session.get(
                f"{DISCORD_API_BASE}/channels/{dm_channel_id}/messages?after={sent_msg_id}&limit=6",
                headers=headers,
                timeout=10,
            ) as resp:
                if resp.status != 200:
                    return []
                messages = await resp.json()
                rows: list[dict[str, Any]] = []
                # Discord returns newest first; iterate oldest first
                for msg in reversed(messages):
                    author = msg.get("author", {})
                    if str(author.get("id", "")) == str(self._donny_bot_id):
                        content = msg.get("content", "")
                        parsed = parse_donny_storeitem_table(content)
                        if not parsed and content:
                            logger.warning(
                                "[MarketLive] Donny DM REST text (unparsed): %s",
                                content[:180].replace("\n", " "),
                            )
                        rows.extend(parsed)
                return rows
        except Exception as exc:
            logger.warning("[MarketLive] REST fallback reading Donny DM failed: %s", exc)
            return []

    async def _query_donny_storeitem(self, keyword: str, force_refresh: bool = False) -> list[dict[str, Any]]:
        """
        Send `.storeitem <keyword>` to Donny via DM (cached & rate-limited),
        collect multi-part replies via Gateway with REST fallback, and return parsed rows.
        """
        kw_key = keyword.strip().lower()
        now = time.monotonic()
        cached = self._storeitem_cache.get(kw_key)
        if not force_refresh and cached and (now - cached[0]) < STOREITEM_CACHE_TTL:
            return cached[1]

        token = os.getenv("DMW_CLONE_TOKEN", "").strip()
        if not token or not self._donny_bot_id:
            logger.warning("[MarketLive] Cannot query Donny DM: missing DMW_CLONE_TOKEN or DONNY_BOT_ID.")
            return []

        async with self._storeitem_lock:
            now = time.monotonic()
            cached = self._storeitem_cache.get(kw_key)
            if not force_refresh and cached and (now - cached[0]) < STOREITEM_CACHE_TTL:
                return cached[1]

            elapsed = now - self._last_storeitem_query_ts
            if elapsed < STOREITEM_MIN_INTERVAL:
                await asyncio.sleep(STOREITEM_MIN_INTERVAL - elapsed)

            async with aiohttp.ClientSession() as session:
                dm_channel_id = await self._ensure_donny_dm_channel(session, token)
                if not dm_channel_id:
                    return []

                self._active_storeitem_buffer = []
                self._storeitem_first_msg_event = asyncio.Event()
                sent_msg_id: Optional[str] = None

                try:
                    headers = {"Authorization": token, "Content-Type": "application/json"}
                    async with session.post(
                        f"{DISCORD_API_BASE}/channels/{dm_channel_id}/messages",
                        headers=headers,
                        json={"content": f".storeitem {kw_key}"},
                        timeout=10,
                    ) as resp:
                        self._last_storeitem_query_ts = time.monotonic()
                        if resp.status not in (200, 201):
                            err_txt = (await resp.text())[:150]
                            logger.warning("[MarketLive] Donny DM send failed HTTP %s: %s", resp.status, err_txt)
                            return []
                        sent_body = await resp.json()
                        sent_msg_id = str(sent_body.get("id", ""))

                    try:
                        await asyncio.wait_for(self._storeitem_first_msg_event.wait(), timeout=4.0)
                        await asyncio.sleep(STOREITEM_MULTI_MSG_WINDOW)
                        rows = list(self._active_storeitem_buffer)
                    except asyncio.TimeoutError:
                        # Gateway didn't receive DM event in time; fetch via REST directly
                        rows = []
                        if sent_msg_id:
                            rows = await self._fetch_donny_dm_history_fallback(
                                session, headers, dm_channel_id, sent_msg_id
                            )
                        if not rows:
                            logger.warning("[MarketLive] Donny DM timed out / empty for '%s'", kw_key)

                    if rows:
                        self._storeitem_cache[kw_key] = (time.monotonic(), rows)
                    return rows
                except Exception as exc:
                    logger.warning("[MarketLive] Error querying Donny DM: %s", exc)
                    return []
                finally:
                    self._active_storeitem_buffer = None
                    self._storeitem_first_msg_event = None

    async def _enrich_shop_items_via_donny_dm(self, shop_data: dict[str, Any]):
        """Attach detailed stats from Donny's `.storeitem` DM output onto matching shop items."""
        keywords_needed: set[str] = set()
        for item in shop_data.get("items", []):
            if not item.get("stats"):
                kw = _needs_stat_enrichment(str(item.get("item_name", "")))
                if kw:
                    keywords_needed.add(kw)

        if not keywords_needed:
            return

        # Wait 1.5s so Donny finishes indexing the newly opened shop before .storeitem is queried
        await asyncio.sleep(1.5)

        fetched_rows: list[dict[str, Any]] = []
        for kw in list(keywords_needed)[:3]:
            rows = await self._query_donny_storeitem(kw, force_refresh=True)
            logger.warning("[MarketLive] Donny DM lookup '%s' -> %d row(s)", kw, len(rows))
            fetched_rows.extend(rows)

        if not fetched_rows:
            logger.warning("[MarketLive] Donny DM returned 0 rows for shop '%s'", shop_data.get("shop_name"))
            return

        target_shop = shop_data.get("shop_name", "").lower().strip()
        target_owner = shop_data.get("owner", "").lower().strip()

        for item in shop_data.get("items", []):
            if item.get("stats"):
                continue
            item_base = str(item.get("item_name", "")).lower().strip()
            item_cost = int(item.get("cost", 0))

            for row in fetched_rows:
                if not row.get("stats"):
                    continue
                same_shop = (
                    row["shop_name"].lower() == target_shop
                    or (target_owner and row["owner"].lower() == target_owner)
                )
                same_item = row["item_name"].lower() == item_base and row["cost"] == item_cost
                if same_shop and same_item:
                    item["stats"] = row["stats"]
                    logger.warning("[MarketLive] Matched stats for %s: %s", item_base, row["stats"])
                    break

    async def process_live_shop_payload(self, shop_data: dict[str, Any]):
        """Fallback pipeline if not overridden by ShopTracker."""
        doc = {
            **shop_data,
            "timestamp": datetime.now(timezone.utc),
        }
        await market_history_col.insert_one(doc)
        if shop_data.get("type") == "open":
            await self.check_augment_filters(shop_data)
        await self.check_market_anomalies(shop_data)

    # =========================================================================
    # 2. AUGMENT STAT SNIPER (AUTO DM) & ON-DEMAND QUICK AUGMENT SEARCH
    # =========================================================================

    async def check_augment_filters(self, shop_data: dict[str, Any]):
        """Match newly listed Augments against every user's saved Augment stat filters."""
        parsed_augs: list[tuple[dict[str, Any], dict[str, Any], float]] = []
        for item in shop_data.get("items", []):
            name = str(item.get("item_name", ""))
            stats = str(item.get("stats", ""))
            cost = self._extract_item_price(item)
            if cost <= 0:
                continue
            aug = parse_augment_details(name, stats)
            if aug:
                parsed_augs.append((item, aug, cost))

        if not parsed_augs:
            return

        cursor = user_slots_col.find(
            {"augment_filters.0": {"$exists": True}},
            {"_id": 1, "augment_filters": 1},
        )

        shop_name = shop_data.get("shop_name", "Unknown")
        owner = shop_data.get("owner", "Unknown")
        map_name = shop_data.get("map", "Unknown")
        now = time.monotonic()

        async for doc in cursor:
            uid = int(doc["_id"])
            rules = doc.get("augment_filters", [])
            matched_entries: list[tuple[dict[str, Any], dict[str, Any], float, str]] = []

            for item, aug, cost in parsed_augs:
                for rule in rules:
                    if _matches_augment_rule(aug, cost, rule):
                        dedup_key = f"{uid}:{owner}:{item['item_name']}:{int(cost)}:{item.get('stats', '')[:40]}"
                        if dedup_key in self._aug_alert_dedup and (now - self._aug_alert_dedup[dedup_key]) < 900:
                            break
                        self._aug_alert_dedup[dedup_key] = now
                        self._aug_alert_dedup.move_to_end(dedup_key)
                        if len(self._aug_alert_dedup) > MAX_AUG_DEDUP_CACHE_SIZE:
                            self._aug_alert_dedup.popitem(last=False)
                        matched_entries.append((item, aug, cost, rule.get("label", "Custom Filter")))
                        break

            if not matched_entries:
                continue

            embed = discord.Embed(
                title="🧬 Augment Filter Match Found!",
                description=f"🏪 **{shop_name}** • Seller: `{owner}` • Location: `{map_name}`",
                color=discord.Color.purple(),
                timestamp=datetime.now(timezone.utc),
            )
            for item, aug, cost, rule_label in matched_entries[:5]:
                prim_text = aug["primary"] or "N/A"
                sec_text = " • ".join(aug["secondaries"]) if aug["secondaries"] else "None"
                embed.add_field(
                    name=f"{item['item_name']} — **{self._format_currency(cost)}**",
                    value=(
                        f"• **Primary:** `{prim_text}`\n"
                        f"• **Secondary ({len(aug['secondaries'])} lines):** `{sec_text}`\n"
                        f"• **Matched Filter:** *{rule_label}*"
                    ),
                    inline=False,
                )
            embed.add_field(name="⌨️ Quick Copy", value=f"```/shop {shop_name}```", inline=False)
            embed.set_footer(text="Manage filters: /menu -> Market Hub -> Augment Filters")

            user = self.bot.get_user(uid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(uid)
                except discord.HTTPException:
                    continue
            try:
                await user.send(embed=embed)
                await asyncio.sleep(0.25)
            except (discord.Forbidden, discord.HTTPException):
                pass

    async def search_augments_live(self, rule: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        """
        Query active Consignment Shops via Donny DM for Augments matching `rule`.
        Falls back to the last 24h of `market_history` if Donny DM is unavailable.
        Returns (matched_list_sorted_by_cost, data_source_label).
        """
        selected_sets = [s.lower() for s in rule.get("sets", []) if s]
        query_keywords = [f"[{s}] augment" for s in selected_sets[:3]] if selected_sets else ["augment"]

        raw_rows: list[dict[str, Any]] = []
        for kw in query_keywords:
            rows = await self._query_donny_storeitem(kw)
            raw_rows.extend(rows)

        source_label = "Live Donny Scan"
        if not raw_rows:
            source_label = "Recent 24h Cache (Donny DM unavailable)"
            since = datetime.now(timezone.utc) - timedelta(hours=24)
            cursor = market_history_col.find(
                {"type": "open", "timestamp": {"$gte": since}, "items.stats": {"$exists": True, "$ne": ""}},
                {"shop_name": 1, "owner": 1, "map": 1, "items": 1},
            ).sort("timestamp", -1).limit(100)
            async for doc in cursor:
                for it in doc.get("items", []):
                    raw_rows.append({
                        "item_name": str(it.get("item_name", "")),
                        "stats": str(it.get("stats", "")),
                        "cost": self._extract_item_price(it),
                        "quantity": int(it.get("quantity", 1)),
                        "shop_name": doc.get("shop_name", "Unknown"),
                        "owner": doc.get("owner", "Unknown"),
                        "map": doc.get("map", "Unknown"),
                    })

        seen_keys: set[str] = set()
        matches: list[dict[str, Any]] = []

        for row in raw_rows:
            name = str(row.get("item_name", ""))
            stats = str(row.get("stats", ""))
            cost = float(row.get("cost", 0))
            if cost <= 0:
                continue

            aug = parse_augment_details(name, stats)
            if not aug:
                continue

            if _matches_augment_rule(aug, cost, rule):
                dedup = f"{row.get('owner', '')}:{name}:{int(cost)}:{stats}"
                if dedup in seen_keys:
                    continue
                seen_keys.add(dedup)
                matches.append({
                    **row,
                    "aug": aug,
                })

        matches.sort(key=lambda x: x["cost"])
        return matches, source_label

    async def open_augment_filter_manager(self, interaction: discord.Interaction):
        """Open the interactive Augment Filter manager for the user."""
        doc = await user_slots_col.find_one({"_id": interaction.user.id}, {"augment_filters": 1})
        rules = doc.get("augment_filters", []) if doc else []
        embed = _build_aug_filters_embed(rules)
        view = AugmentFilterManagerView(self, interaction.user.id, rules)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def open_augment_quick_search(self, interaction: discord.Interaction):
        """Open the interactive On-Demand Quick Augment Search panel."""
        embed = discord.Embed(
            title="🔍 Quick Augment Search (Live)",
            description=(
                "Search active Consignment Shops right now by **Set**, **Slot**, "
                "**Minimum Secondary Lines**, **Primary Stat**, **Secondary Stats**, and **Max Price**.\n\n"
                "1. Pick **Set(s)** (optional — up to 3 sets per live scan).\n"
                "2. Pick **Slot(s)** (optional).\n"
                "3. Click **Next: Enter Stats & Search**."
            ),
            color=discord.Color.teal(),
        )
        view = AugmentQuickSearchView(self, interaction.user.id)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # =========================================================================
    # 3. REAL-TIME CHEAP DEAL & PRICE SPIKE DM ALERTS (WITH DETAILED STATS)
    # =========================================================================

    def _is_anomaly_on_cooldown(self, cooldown_key: str) -> bool:
        now = time.monotonic()
        last_ts = self._market_alert_cooldowns.get(cooldown_key)
        if last_ts is not None and (now - last_ts) < ALERT_COOLDOWN_SECONDS:
            return True

        self._market_alert_cooldowns[cooldown_key] = now
        self._market_alert_cooldowns.move_to_end(cooldown_key)
        if len(self._market_alert_cooldowns) > MAX_ALERT_CACHE_SIZE:
            self._market_alert_cooldowns.popitem(last=False)
        return False

    @staticmethod
    def _extract_item_price(item: dict[str, Any]) -> float:
        for key in ("cost", "price", "unit_price"):
            val = item.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return float(val)
        return 0.0

    @staticmethod
    def _format_currency(amount: float) -> str:
        """Format raw DMW Bit values into native Tera (T), Mega (M), and Bit (B)."""
        if amount >= 1_000_000:
            tera = amount / 1_000_000
            return f"{tera:.2f}T".rstrip("0").rstrip(".")
        if amount >= 1_000:
            mega = amount / 1_000
            return f"{mega:.1f}M".rstrip("0").rstrip(".")
        return f"{amount:,.0f}B"

    async def check_market_anomalies(self, shop_data: dict[str, Any]):
        """
        Detect notable price drops (Cheap Deals) and high-value buyouts (Price Spikes)
        and send Direct Messages with full item stats exclusively to opted-in users.
        """
        update_type = shop_data.get("type", "open")
        item_map: dict[str, dict[str, Any]] = {}

        for item in shop_data.get("items", []):
            raw_name = str(item.get("item_name", "")).strip()
            stats = str(item.get("stats", "")).strip()
            price = self._extract_item_price(item)
            if not raw_name or price <= 0:
                continue
            key = raw_name.lower()
            if key not in item_map:
                item_map[key] = {"display_name": raw_name.title(), "price": price, "stats": stats}
            else:
                if update_type == "open" and price < item_map[key]["price"]:
                    item_map[key]["price"] = price
                    item_map[key]["stats"] = stats
                elif update_type == "sold" and price > item_map[key]["price"]:
                    item_map[key]["price"] = price
                    item_map[key]["stats"] = stats

        if not item_map:
            return

        candidate_keys = list(item_map.keys())
        seven_days_ago = datetime.now(timezone.utc) - timedelta(days=7)
        ten_mins_ago = datetime.now(timezone.utc) - timedelta(minutes=10)

        pipeline = [
            {"$match": {"timestamp": {"$gte": seven_days_ago, "$lt": ten_mins_ago}}},
            {"$unwind": "$items"},
            {
                "$project": {
                    "item_key": {"$toLower": "$items.item_name"},
                    "price": {
                        "$ifNull": [
                            "$items.cost",
                            {"$ifNull": ["$items.price", "$items.unit_price"]},
                        ]
                    },
                }
            },
            {"$match": {"item_key": {"$in": candidate_keys}, "price": {"$gt": 0}}},
            {"$group": {"_id": "$item_key", "prices": {"$push": "$price"}}},
        ]

        alerts: list[tuple[str, str, float, float, float, str]] = []
        async for row in market_history_col.aggregate(pipeline):
            key = row["_id"]
            hist_prices = [float(p) for p in row.get("prices", []) if p and p > 0]
            if len(hist_prices) < MIN_HISTORY_SAMPLES or key not in item_map:
                continue

            median_price = statistics.median(hist_prices)
            cur_price = item_map[key]["price"]
            item_stats = item_map[key]["stats"]

            if max(cur_price, median_price) < MIN_ANOMALY_PRICE or median_price <= 0:
                continue

            ratio = cur_price / median_price
            pct_change = (ratio - 1.0) * 100

            if update_type == "sold" and ratio >= WHALE_SPIKE_RATIO:
                if not self._is_anomaly_on_cooldown(f"whale:{key}"):
                    alerts.append(("SPIKE", item_map[key]["display_name"], cur_price, median_price, pct_change, item_stats))
            elif update_type == "open" and ratio <= DUMP_DROP_RATIO:
                if not self._is_anomaly_on_cooldown(f"dump:{key}"):
                    alerts.append(("DEAL", item_map[key]["display_name"], cur_price, median_price, pct_change, item_stats))

        if not alerts:
            return

        alerts.sort(key=lambda x: abs(x[4]), reverse=True)
        top_alerts = alerts[:3]

        shop_name = shop_data.get("shop_name", "Unknown")
        owner = shop_data.get("owner", "Unknown")
        map_name = shop_data.get("map", "Unknown")

        embed = discord.Embed(
            title="📢 Personal Market Price Alert",
            description=f"🏪 **{shop_name}** • Seller: `{owner}` • Location: `{map_name}`",
            color=discord.Color.green() if update_type == "open" else discord.Color.orange(),
            timestamp=datetime.now(timezone.utc),
        )

        searchable_texts: list[str] = []
        for kind, name, cur_p, med_p, pct, item_stats in top_alerts:
            cur_str = self._format_currency(cur_p)
            med_str = self._format_currency(med_p)
            searchable_texts.append(f"{name.lower()} {item_stats.lower()}".strip())

            stats_line = f"\n• **Stats:** `{item_stats}`" if item_stats else ""
            if kind == "DEAL":
                discount = abs(pct)
                tag = f"💸 **CHEAP DEAL ({discount:.0f}% OFF)**"
                value_text = f"• Listed At: **{cur_str}** (Normal price: ~`{med_str}`){stats_line}"
            else:
                tag = f"🔥 **BOUGHT HIGH (+{pct:.0f}%)**"
                value_text = f"• Sold For: **{cur_str}** (Normal price: ~`{med_str}`){stats_line}"

            embed.add_field(
                name=f"{tag} — {name}",
                value=value_text,
                inline=False,
            )

        if update_type == "open":
            embed.add_field(name="⌨️ Quick Copy", value=f"```/shop {shop_name}```", inline=False)

        embed.set_footer(
            text="To turn off or edit alerts: /menu -> Market & Community -> Market Hub -> Deal & Digest Alerts"
        )
        await self._dispatch_anomaly_dms(embed, [a[1].lower() for a in top_alerts], searchable_texts)

    # =========================================================================
    # 4. AUTOMATED NIGHTLY MARKET DIGEST & OWNER CONTROL PANEL
    # =========================================================================

    async def build_daily_digest_embed(self) -> Optional[discord.Embed]:
        """Build the 24h Market Digest Embed via MongoDB aggregation."""
        now = datetime.now(timezone.utc)
        day_1_start = now - timedelta(hours=24)
        day_2_start = now - timedelta(hours=48)

        pipeline = [
            {"$match": {"timestamp": {"$gte": day_2_start}}},
            {"$unwind": "$items"},
            {
                "$project": {
                    "item_name": "$items.item_name",
                    "item_key": {"$toLower": "$items.item_name"},
                    "price": {
                        "$ifNull": [
                            "$items.cost",
                            {"$ifNull": ["$items.price", "$items.unit_price"]},
                        ]
                    },
                    "period": {
                        "$cond": [{"$gte": ["$timestamp", day_1_start]}, "today", "yesterday"]
                    },
                }
            },
            {"$match": {"price": {"$gt": 0}}},
            {
                "$group": {
                    "_id": {"key": "$item_key", "period": "$period"},
                    "display_name": {"$first": "$item_name"},
                    "avg_price": {"$avg": "$price"},
                    "min_price": {"$min": "$price"},
                    "listings": {"$sum": 1},
                }
            },
        ]

        stats_by_item: dict[str, dict[str, Any]] = {}
        async for row in market_history_col.aggregate(pipeline):
            key = row["_id"]["key"]
            period = row["_id"]["period"]
            entry = stats_by_item.setdefault(key, {"name": row["display_name"]})
            entry[period] = {
                "avg": float(row["avg_price"]),
                "min": float(row["min_price"]),
                "count": int(row["listings"]),
            }

        movers = []
        most_listed = []
        for entry in stats_by_item.values():
            today = entry.get("today")
            yesterday = entry.get("yesterday")
            if today:
                most_listed.append((entry["name"], today["count"], today["min"]))
            if today and yesterday and yesterday["avg"] > 0 and today["count"] >= 2:
                pct = ((today["avg"] - yesterday["avg"]) / yesterday["avg"]) * 100
                movers.append((entry["name"], pct, today["min"]))

        if not movers and not most_listed:
            return None

        movers.sort(key=lambda x: x[1], reverse=True)
        top_gainers = [m for m in movers if m[1] > 3][:3]
        top_losers = sorted([m for m in movers if m[1] < -3], key=lambda x: x[1])[:3]
        most_listed.sort(key=lambda x: x[1], reverse=True)
        top_volume = most_listed[:3]

        embed = discord.Embed(
            title="📊 Nightly Market Digest (24h Report)",
            description="Automated price movement summary across DMW Consignment Shops:",
            color=discord.Color.blurple(),
            timestamp=now,
        )

        gainers_text = "\n".join(
            f"• **{name.title()}**: **+{pct:.1f}%** (Lowest: `{self._format_currency(floor)}`)"
            for name, pct, floor in top_gainers
        ) or "No significant price spikes today."

        losers_text = "\n".join(
            f"• **{name.title()}**: **{pct:.1f}%** (Lowest: `{self._format_currency(floor)}`)"
            for name, pct, floor in top_losers
        ) or "No major price drops today."

        volume_text = "\n".join(
            f"• **{name.title()}**: `{count}` listings (Lowest: `{self._format_currency(floor)}`)"
            for name, count, floor in top_volume
        ) or "Insufficient volume data."

        embed.add_field(name="📈 Top Price Gainers", value=gainers_text, inline=False)
        embed.add_field(name="📉 Best Bargains / Drops", value=losers_text, inline=False)
        embed.add_field(name="🔥 Most Active Volume", value=volume_text, inline=False)
        embed.set_footer(
            text="To turn off Nightly Digest DMs: /menu -> Market & Community -> Market Hub -> Deal & Digest Alerts"
        )
        return embed

    @tasks.loop(time=DIGEST_TIME_UTC)
    async def daily_market_digest(self):
        """Send the scheduled 24h market report via DM to opted-in subscribers."""
        embed = await self.build_daily_digest_embed()
        if embed is None:
            return
        await self._dispatch_digest_dms(embed)

    @daily_market_digest.before_loop
    async def _before_daily_digest(self):
        await self.bot.wait_until_ready()

    async def open_market_live_control(self, interaction: discord.Interaction):
        """Owner-only control panel to inspect 24/7 Gateway status and test/send Market Digest DMs."""
        if not await check_is_owner(self.bot, interaction.user):
            await interaction.response.send_message(
                "⛔ Bot Owner permission required.", ephemeral=True
            )
            return

        has_token = bool(os.getenv("DMW_CLONE_TOKEN", "").strip())
        gw_running = bool(self._gateway_task and not self._gateway_task.done())
        if gw_running:
            gw_status = "🟢 Running (24/7 Live)"
        elif has_token:
            gw_status = "🔴 Stopped / Reconnecting"
        else:
            gw_status = "⚪ Disabled (`DMW_CLONE_TOKEN` not set)"

        next_run = self.daily_market_digest.next_iteration
        next_run_str = f"<t:{int(next_run.timestamp())}:R>" if next_run else "Not scheduled"
        donny_str = f"`{self._donny_bot_id}`" if self._donny_bot_id else "Auto-detecting..."

        embed = discord.Embed(
            title="📡 Market Live Engine — Owner Control",
            color=discord.Color.dark_teal(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="24/7 Gateway Listener", value=gw_status, inline=False)
        embed.add_field(name="Next Auto Digest", value=next_run_str, inline=True)
        embed.add_field(name="Donny DM Stats Lookup", value=donny_str, inline=True)
        embed.add_field(
            name="Tracked Channels",
            value=f"Open: `{SHOP_OPEN_CHANNEL_ID}`\nSold: `{SHOP_SOLD_CHANNEL_ID}`",
            inline=False,
        )

        view = _MarketDigestControlView(self)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # =========================================================================
    # 5. USER DEAL & DIGEST SUBSCRIPTION ENGINE (OPT-IN / CUSTOM KEYWORDS)
    # =========================================================================

    async def get_user_deal_prefs(self, user_id: int) -> dict[str, Any]:
        """Fetch user's market news & custom deal alert preferences from user_slots."""
        doc = await user_slots_col.find_one(
            {"_id": user_id},
            {"deal_alert_mode": 1, "digest_dm_enabled": 1, "deal_items": 1},
        )
        if not doc:
            return {"deal_alert_mode": "off", "digest_dm_enabled": False, "deal_items": []}
        return {
            "deal_alert_mode": doc.get("deal_alert_mode", "off"),
            "digest_dm_enabled": bool(doc.get("digest_dm_enabled", False)),
            "deal_items": [str(x).lower().strip() for x in doc.get("deal_items", []) if x],
        }

    async def _dispatch_anomaly_dms(
        self,
        embed: discord.Embed,
        triggered_item_keys: list[str],
        searchable_texts: Optional[list[str]] = None,
    ):
        """Send DM alerts to users subscribed to 'all' or matching 'watchlist' item/stat keywords."""
        if not triggered_item_keys:
            return

        texts_to_match = searchable_texts or triggered_item_keys

        watchlist_user_ids: set[int] = set()
        sub_cursor = shop_subscriptions_col.find(
            {"_id": {"$in": triggered_item_keys}},
            {"subscribers.user_id": 1},
        )
        async for sub_doc in sub_cursor:
            for sub in sub_doc.get("subscribers", []):
                if sub.get("user_id"):
                    watchlist_user_ids.add(int(sub["user_id"]))

        cursor = user_slots_col.find(
            {"deal_alert_mode": {"$in": ["all", "watchlist"]}},
            {"_id": 1, "deal_alert_mode": 1, "deal_items": 1},
        )

        target_users: list[int] = []
        async for doc in cursor:
            uid = int(doc["_id"])
            mode = doc.get("deal_alert_mode", "off")
            if mode == "all":
                target_users.append(uid)
            elif mode == "watchlist":
                keywords = [
                    str(k).lower().strip()
                    for k in doc.get("deal_items", [])
                    if len(str(k).strip()) >= 3
                ]
                matched_kw = any(kw in txt for kw in keywords for txt in texts_to_match)
                if matched_kw or uid in watchlist_user_ids:
                    target_users.append(uid)

        for uid in target_users:
            user = self.bot.get_user(uid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(uid)
                except discord.HTTPException:
                    continue
            try:
                await user.send(
                    content=(
                        "🔔 **Personal Market Alert**\n"
                        "*(To turn off or edit alerts, type `/menu` → **Market & Community** → **Market Hub** → **Deal & Digest Alerts**)*"
                    ),
                    embed=embed,
                )
                await asyncio.sleep(0.25)
            except (discord.Forbidden, discord.HTTPException):
                pass

    async def _dispatch_digest_dms(self, embed: discord.Embed):
        """Send the 24h Nightly Market Digest via DM to opted-in subscribers."""
        cursor = user_slots_col.find({"digest_dm_enabled": True}, {"_id": 1})
        async for doc in cursor:
            uid = int(doc["_id"])
            user = self.bot.get_user(uid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(uid)
                except discord.HTTPException:
                    continue
            try:
                await user.send(
                    content=(
                        "📊 **Your Subscribed Nightly Market Report**\n"
                        "*(To turn off this daily DM, type `/menu` → **Market & Community** → **Market Hub** → **Deal & Digest Alerts**)*"
                    ),
                    embed=embed,
                )
                await asyncio.sleep(0.25)
            except (discord.Forbidden, discord.HTTPException):
                pass

    async def open_deal_alert_preferences(self, interaction: discord.Interaction):
        """Open the interactive personal Market Deal & Digest subscription panel."""
        prefs = await self.get_user_deal_prefs(interaction.user.id)
        embed = _build_deal_prefs_embed(prefs)
        view = DealAlertPrefsView(self, interaction.user.id, prefs)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


# =============================================================================
# UI VIEWS & MODALS — OWNER DIGEST CONTROL
# =============================================================================

class _MarketDigestControlView(discord.ui.View):
    """Ephemeral Owner buttons to preview or send the 24h Market Digest to DM subscribers."""

    def __init__(self, cog: MarketLiveEngineMixin):
        super().__init__(timeout=180)
        self.cog = cog

    @discord.ui.button(label="Preview Digest (Private)", style=discord.ButtonStyle.secondary, emoji="👁️")
    async def preview_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        embed = await self.cog.build_daily_digest_embed()
        if embed is None:
            await interaction.followup.send(
                "Not enough `market_history` data in the last 48 hours to generate a digest.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            content="**Preview only (not sent to subscribers):**",
            embed=embed,
            ephemeral=True,
        )

    @discord.ui.button(label="Send Digest to DM Subscribers", style=discord.ButtonStyle.primary, emoji="📨")
    async def broadcast_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        embed = await self.cog.build_daily_digest_embed()
        if embed is None:
            await interaction.followup.send(
                "Cannot send: insufficient `market_history` data in the last 48 hours.",
                ephemeral=True,
            )
            return
        await self.cog._dispatch_digest_dms(embed)
        await interaction.followup.send(
            "✅ Nightly Market Digest sent via DM to all subscribed users.",
            ephemeral=True,
        )


# =============================================================================
# UI VIEWS & MODALS — DEAL & DIGEST PREFERENCES
# =============================================================================

def _build_deal_prefs_embed(prefs: dict[str, Any]) -> discord.Embed:
    mode = prefs.get("deal_alert_mode", "off")
    digest_on = prefs.get("digest_dm_enabled", False)
    items: list[str] = prefs.get("deal_items", [])

    mode_labels = {
        "all": "🌐 **All Major Deals & Spikes** (100M+ items)",
        "watchlist": "🎯 **My Selected Items Only** (+ My Watchlist)",
        "off": "🔕 **OFF** (No Deal Alert DMs)",
    }

    embed = discord.Embed(
        title="🔔 Market Deal, Digest & Augment Tools",
        description=(
            "Customize how **MyKBot** notifies you via Direct Message (DM) "
            "or run a live **Augment Quick Search** across Consignment Shops:\n\n"
            f"**⚡ Live Deal Alerts:** {mode_labels.get(mode, mode_labels['off'])}\n"
            f"**📊 Nightly Digest (21:00 VN):** `{'🟢 ON' if digest_on else '🔴 OFF'}`"
        ),
        color=discord.Color.gold(),
    )

    if items:
        formatted = ", ".join(f"`{i.title()}`" for i in items[:15])
        embed.add_field(
            name=f"🎯 Custom Alert Keywords ({len(items)}/15)",
            value=f"{formatted}\n*(Matches item names OR detailed stats like `attack`, `skill (%)`)*",
            inline=False,
        )
    else:
        embed.add_field(
            name="🎯 Custom Alert Keywords (0/15)",
            value="No custom keywords set. Click **➕ Add Items** below to track specific items or stats.",
            inline=False,
        )

    embed.set_footer(text="Make sure your Server Privacy Settings allow DMs from server members.")
    return embed


class MarketAlertSubscribeView(discord.ui.View):
    """Persistent 1-click button kept for backwards compatibility on older messages."""

    def __init__(self, cog: MarketLiveEngineMixin):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Alert Settings / Subscribe DM",
        style=discord.ButtonStyle.secondary,
        emoji="🔔",
        custom_id="myk_market_deal_prefs_v1",
    )
    async def open_prefs_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.open_deal_alert_preferences(interaction)


class _AddDealKeywordsModal(discord.ui.Modal, title="🎯 Add Market Deal Keywords"):
    """Modal allowing users to add up to 15 item or stat keywords (comma-separated)."""

    keywords_input = discord.ui.TextInput(
        label="Item or Stat Keyword(s) — separate by comma",
        placeholder="e.g., [at] augment, skill (%), attack",
        required=True,
        max_length=200,
    )

    def __init__(self, parent_view: "DealAlertPrefsView"):
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction):
        raw_parts = [p.strip().lower() for p in self.keywords_input.value.split(",")]
        valid_new = [p for p in raw_parts if len(p) >= 3]

        if not valid_new:
            return await interaction.response.send_message(
                "❌ Each keyword must be at least 3 characters long.", ephemeral=True
            )

        current_items = list(self.parent_view.prefs.get("deal_items", []))
        for kw in valid_new:
            if kw not in current_items and len(current_items) < 15:
                current_items.append(kw)

        new_mode = self.parent_view.prefs.get("deal_alert_mode", "off")
        if new_mode == "off":
            new_mode = "watchlist"

        await user_slots_col.update_one(
            {"_id": self.parent_view.user_id},
            {"$set": {"deal_items": current_items, "deal_alert_mode": new_mode}},
            upsert=True,
        )
        self.parent_view.prefs["deal_items"] = current_items
        self.parent_view.prefs["deal_alert_mode"] = new_mode
        self.parent_view._refresh_components()

        await interaction.response.edit_message(
            embed=_build_deal_prefs_embed(self.parent_view.prefs),
            view=self.parent_view,
        )


class _RemoveDealKeywordSelect(discord.ui.Select):
    """Dropdown to remove a tracked deal keyword."""

    def __init__(self, parent_view: "DealAlertPrefsView", items: list[str]):
        self.parent_view = parent_view
        options = [
            discord.SelectOption(label=kw.title()[:100], value=kw, emoji="🗑️")
            for kw in items[:15]
        ]
        super().__init__(placeholder="🗑️ Select a keyword to remove...", options=options, row=2)

    async def callback(self, interaction: discord.Interaction):
        to_remove = self.values[0]
        updated = [kw for kw in self.parent_view.prefs.get("deal_items", []) if kw != to_remove]

        await user_slots_col.update_one(
            {"_id": self.parent_view.user_id},
            {"$set": {"deal_items": updated}},
            upsert=True,
        )
        self.parent_view.prefs["deal_items"] = updated
        self.parent_view._refresh_components()

        await interaction.response.edit_message(
            embed=_build_deal_prefs_embed(self.parent_view.prefs),
            view=self.parent_view,
        )


class DealAlertPrefsView(discord.ui.View):
    """Interactive ephemeral panel for managing Market Deal, Digest, Augment Sniper & Quick Search."""

    def __init__(self, cog: MarketLiveEngineMixin, user_id: int, prefs: dict[str, Any]):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.prefs = prefs
        self._refresh_components()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("⛔ This panel belongs to another user.", ephemeral=True)
            return False
        return True

    def _refresh_components(self):
        self.clear_items()
        mode = self.prefs.get("deal_alert_mode", "off")
        digest_on = self.prefs.get("digest_dm_enabled", False)
        items = self.prefs.get("deal_items", [])

        btn_all = discord.ui.Button(
            label="All Deals",
            emoji="🌐",
            style=discord.ButtonStyle.success if mode == "all" else discord.ButtonStyle.secondary,
            row=0,
        )
        btn_all.callback = lambda i: self._set_mode(i, "all")

        btn_watch = discord.ui.Button(
            label="My Items Only",
            emoji="🎯",
            style=discord.ButtonStyle.success if mode == "watchlist" else discord.ButtonStyle.secondary,
            row=0,
        )
        btn_watch.callback = lambda i: self._set_mode(i, "watchlist")

        btn_off = discord.ui.Button(
            label="Turn Off",
            emoji="🔕",
            style=discord.ButtonStyle.danger if mode == "off" else discord.ButtonStyle.secondary,
            row=0,
        )
        btn_off.callback = lambda i: self._set_mode(i, "off")

        self.add_item(btn_all)
        self.add_item(btn_watch)
        self.add_item(btn_off)

        btn_digest = discord.ui.Button(
            label=f"Digest DM: {'ON' if digest_on else 'OFF'}",
            emoji="📊",
            style=discord.ButtonStyle.primary if digest_on else discord.ButtonStyle.secondary,
            row=1,
        )
        btn_digest.callback = self._toggle_digest

        btn_add = discord.ui.Button(
            label="Add Items",
            emoji="➕",
            style=discord.ButtonStyle.success,
            disabled=(len(items) >= 15),
            row=1,
        )
        btn_add.callback = lambda i: i.response.send_modal(_AddDealKeywordsModal(self))

        btn_aug_filters = discord.ui.Button(
            label="Augment Filters",
            emoji="🧬",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        btn_aug_filters.callback = lambda i: self.cog.open_augment_filter_manager(i)

        btn_aug_search = discord.ui.Button(
            label="Quick Search Aug",
            emoji="🔍",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        btn_aug_search.callback = lambda i: self.cog.open_augment_quick_search(i)

        self.add_item(btn_digest)
        self.add_item(btn_add)
        self.add_item(btn_aug_filters)
        self.add_item(btn_aug_search)

        if items:
            self.add_item(_RemoveDealKeywordSelect(self, items))

    async def _set_mode(self, interaction: discord.Interaction, new_mode: str):
        await user_slots_col.update_one(
            {"_id": self.user_id},
            {"$set": {"deal_alert_mode": new_mode}},
            upsert=True,
        )
        self.prefs["deal_alert_mode"] = new_mode
        self._refresh_components()
        await interaction.response.edit_message(embed=_build_deal_prefs_embed(self.prefs), view=self)

    async def _toggle_digest(self, interaction: discord.Interaction):
        new_val = not self.prefs.get("digest_dm_enabled", False)
        await user_slots_col.update_one(
            {"_id": self.user_id},
            {"$set": {"digest_dm_enabled": new_val}},
            upsert=True,
        )
        self.prefs["digest_dm_enabled"] = new_val
        self._refresh_components()
        await interaction.response.edit_message(embed=_build_deal_prefs_embed(self.prefs), view=self)


# =============================================================================
# UI VIEWS & MODALS — AUGMENT STAT SNIPER FILTERS (AUTO DM)
# =============================================================================

def _format_aug_rule_summary(rule: dict[str, Any]) -> str:
    sets = "/".join(rule.get("sets", [])) or "Any Set"
    slots = ",".join(str(s) for s in rule.get("slots", [])) or "Any"
    parts = [f"**[{sets}]** Slot `{slots}`"]
    if rule.get("min_sub_lines", 0) > 0:
        parts.append(f"`>={rule['min_sub_lines']}` lines")
    if rule.get("primary"):
        parts.append(f"Primary: `{rule['primary']}`")
    if rule.get("secondaries"):
        parts.append(f"Sub: `{', '.join(rule['secondaries'])}`")
    if rule.get("max_price", 0) > 0:
        parts.append(f"<= `{MarketLiveEngineMixin._format_currency(rule['max_price'])}`")
    return " | ".join(parts)


def _build_aug_filters_embed(rules: list[dict[str, Any]]) -> discord.Embed:
    embed = discord.Embed(
        title="🧬 Augment Stat Sniper Filters",
        description=(
            "Get an instant DM whenever a Consignment Shop lists an **Augment** "
            "matching your exact **Set, Slot, Line Count, Primary & Secondary stats**.\n\n"
            f"**Active Filters:** `{len(rules)}/10`"
        ),
        color=discord.Color.purple(),
    )
    if rules:
        lines = [f"`{idx + 1}.` {_format_aug_rule_summary(r)}" for idx, r in enumerate(rules)]
        embed.add_field(name="📋 Your Saved Filters", value="\n".join(lines)[:1024], inline=False)
    else:
        embed.add_field(
            name="📋 Your Saved Filters",
            value="No Augment filters yet. Click **➕ New Augment Filter** below to create one!",
            inline=False,
        )
    embed.set_footer(
        text="Shortcuts: at, hp, sk, cd, de, ds, ht, ele, fire, dark, earth, thunder • Duplicate subs supported"
    )
    return embed


class _AugmentStatsModal(discord.ui.Modal, title="🧬 Set Augment Stats & Price"):
    # Note: Discord requires every TextInput label to be <= 45 characters!
    min_lines_input = discord.ui.TextInput(
        label="Min Secondary Lines (1-4, optional)",
        placeholder="e.g. 4 (leave blank for any number of lines)",
        required=False,
        max_length=2,
    )
    primary_input = discord.ui.TextInput(
        label="Primary Stat (Slot 2/4/6 or 'none')",
        placeholder="e.g. attack, max hp, defense, max ds, none",
        required=False,
        max_length=60,
    )
    secondary_input = discord.ui.TextInput(
        label="Secondary Stats (comma-separated)",
        placeholder="e.g. attack, skill  OR  fire, wood  OR  ele, ele",
        required=False,
        max_length=120,
    )
    max_price_input = discord.ui.TextInput(
        label="Max Price (optional — e.g. 50T, 200M)",
        placeholder="Leave blank for any price",
        required=False,
        max_length=30,
    )

    def __init__(self, builder: "AugmentFilterBuilderView"):
        super().__init__()
        self.builder = builder

    async def on_submit(self, interaction: discord.Interaction):
        raw_lines = self.min_lines_input.value.strip()
        min_sub_lines = int(raw_lines) if raw_lines.isdigit() else 0
        primary = self.primary_input.value.strip()
        secondaries = [s.strip() for s in self.secondary_input.value.split(",") if s.strip()]
        max_price = parse_price_input(self.max_price_input.value)

        new_rule = {
            "sets": self.builder.selected_sets,
            "slots": self.builder.selected_slots,
            "min_sub_lines": min_sub_lines,
            "primary": primary,
            "secondaries": secondaries,
            "max_price": max_price,
        }
        new_rule["label"] = _format_aug_rule_summary(new_rule).replace("*", "").replace("`", "")[:80]

        rules = list(self.builder.manager.rules)
        if len(rules) >= 10:
            return await interaction.response.send_message(
                "❌ Maximum 10 Augment filters reached.", ephemeral=True
            )

        rules.append(new_rule)
        await user_slots_col.update_one(
            {"_id": self.builder.user_id},
            {"$set": {"augment_filters": rules}},
            upsert=True,
        )
        self.builder.manager.rules = rules
        self.builder.manager._refresh()
        await interaction.response.edit_message(
            embed=_build_aug_filters_embed(rules),
            view=self.builder.manager,
        )


class AugmentFilterBuilderView(discord.ui.View):
    """Step 1: Pick Set(s) and Slot(s) via dropdowns, then click Next to enter stats."""

    def __init__(self, manager: "AugmentFilterManagerView", user_id: int):
        super().__init__(timeout=180)
        self.manager = manager
        self.user_id = user_id
        self.selected_sets: list[str] = []
        self.selected_slots: list[int] = []

        set_select = discord.ui.Select(
            placeholder="1️⃣ Select Set(s) (leave untouched = Any Set)",
            min_values=1,
            max_values=7,
            options=[
                discord.SelectOption(label="AT (Attack)", value="AT"),
                discord.SelectOption(label="HP (Max HP)", value="HP"),
                discord.SelectOption(label="SK (Skill)", value="SK"),
                discord.SelectOption(label="CD (Crit Damage)", value="CD"),
                discord.SelectOption(label="SS (Skill / Special)", value="SS"),
                discord.SelectOption(label="DE (Defense)", value="DE"),
                discord.SelectOption(label="DS (Max DS)", value="DS"),
            ],
            row=0,
        )
        set_select.callback = self._on_set_change
        self.add_item(set_select)

        slot_select = discord.ui.Select(
            placeholder="2️⃣ Select Slot(s) (leave untouched = Any Slot)",
            min_values=1,
            max_values=6,
            options=[discord.SelectOption(label=f"Slot {i}", value=str(i)) for i in range(1, 7)],
            row=1,
        )
        slot_select.callback = self._on_slot_change
        self.add_item(slot_select)

    async def _on_set_change(self, interaction: discord.Interaction):
        self.selected_sets = list(interaction.data.get("values", []))
        await interaction.response.defer()

    async def _on_slot_change(self, interaction: discord.Interaction):
        self.selected_slots = sorted(int(v) for v in interaction.data.get("values", []))
        await interaction.response.defer()

    @discord.ui.button(label="Next: Enter Stats & Save ➡️", style=discord.ButtonStyle.success, row=2)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_AugmentStatsModal(self))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=2)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            embed=_build_aug_filters_embed(self.manager.rules),
            view=self.manager,
        )


class _RemoveAugFilterSelect(discord.ui.Select):
    def __init__(self, manager: "AugmentFilterManagerView", rules: list[dict[str, Any]]):
        self.manager = manager
        options = [
            discord.SelectOption(
                label=f"#{i + 1}: {r.get('label', 'Filter')[:90]}",
                value=str(i),
                emoji="🗑️",
            )
            for i, r in enumerate(rules[:10])
        ]
        super().__init__(placeholder="🗑️ Select a filter to delete...", options=options, row=1)

    async def callback(self, interaction: discord.Interaction):
        idx = int(self.values[0])
        updated = [r for i, r in enumerate(self.manager.rules) if i != idx]
        await user_slots_col.update_one(
            {"_id": self.manager.user_id},
            {"$set": {"augment_filters": updated}},
            upsert=True,
        )
        self.manager.rules = updated
        self.manager._refresh()
        await interaction.response.edit_message(
            embed=_build_aug_filters_embed(updated),
            view=self.manager,
        )


class AugmentFilterManagerView(discord.ui.View):
    def __init__(self, cog: MarketLiveEngineMixin, user_id: int, rules: list[dict[str, Any]]):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.rules = rules
        self._refresh()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("⛔ This panel belongs to another user.", ephemeral=True)
            return False
        return True

    def _refresh(self):
        self.clear_items()
        btn_new = discord.ui.Button(
            label="New Augment Filter",
            emoji="➕",
            style=discord.ButtonStyle.success,
            disabled=(len(self.rules) >= 10),
            row=0,
        )
        btn_new.callback = self._open_builder
        self.add_item(btn_new)

        btn_search = discord.ui.Button(
            label="Quick Search Now",
            emoji="🔍",
            style=discord.ButtonStyle.primary,
            row=0,
        )
        btn_search.callback = lambda i: self.cog.open_augment_quick_search(i)
        self.add_item(btn_search)

        if self.rules:
            self.add_item(_RemoveAugFilterSelect(self, self.rules))

    async def _open_builder(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🧬 Create New Augment Filter",
            description=(
                "1. Pick **Set(s)** (e.g. `AT`, `CD`) — optional.\n"
                "2. Pick **Slot(s)** (e.g. `Slot 2`, `Slot 4`, `Slot 6`) — optional.\n"
                "3. Click **Next** to enter **Min Lines**, **Primary Stat**, **Secondary Stats**, and **Max Price**."
            ),
            color=discord.Color.purple(),
        )
        await interaction.response.edit_message(
            embed=embed,
            view=AugmentFilterBuilderView(self, self.user_id),
        )


# =============================================================================
# UI VIEWS & MODALS — ON-DEMAND QUICK AUGMENT SEARCH
# =============================================================================

class _AugmentQuickSearchModal(discord.ui.Modal, title="🔍 Quick Augment Search Filters"):
    # Note: Discord requires every TextInput label to be <= 45 characters!
    min_lines_input = discord.ui.TextInput(
        label="Min Secondary Lines (1-4, optional)",
        placeholder="e.g. 4 (leave blank for any number of lines)",
        required=False,
        max_length=2,
    )
    primary_input = discord.ui.TextInput(
        label="Primary Stat (Slot 2/4/6 or 'none')",
        placeholder="e.g. attack, max hp, defense, max ds, none",
        required=False,
        max_length=60,
    )
    secondary_input = discord.ui.TextInput(
        label="Secondary Stats (comma-separated)",
        placeholder="e.g. attack, skill  OR  fire, wood  OR  ele, ele",
        required=False,
        max_length=120,
    )
    max_price_input = discord.ui.TextInput(
        label="Max Price (optional — e.g. 50T, 200M)",
        placeholder="Leave blank for any price",
        required=False,
        max_length=30,
    )

    def __init__(self, search_view: "AugmentQuickSearchView"):
        super().__init__()
        self.search_view = search_view

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)

        raw_lines = self.min_lines_input.value.strip()
        min_sub_lines = int(raw_lines) if raw_lines.isdigit() else 0
        primary = self.primary_input.value.strip()
        secondaries = [s.strip() for s in self.secondary_input.value.split(",") if s.strip()]
        max_price = parse_price_input(self.max_price_input.value)

        rule = {
            "sets": self.search_view.selected_sets,
            "slots": self.search_view.selected_slots,
            "min_sub_lines": min_sub_lines,
            "primary": primary,
            "secondaries": secondaries,
            "max_price": max_price,
        }

        matches, source_label = await self.search_view.cog.search_augments_live(rule)
        criteria_text = _format_aug_rule_summary(rule)

        if not matches:
            embed = discord.Embed(
                title="🔍 Quick Augment Search — No Matches",
                description=(
                    f"**Filter:** {criteria_text}\n"
                    f"**Source:** `{source_label}`\n\n"
                    "No currently listed Augments matched your criteria. "
                    "Tip: Save this as an **Augment Filter** to get an automatic DM when one appears!"
                ),
                color=discord.Color.orange(),
                timestamp=datetime.now(timezone.utc),
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        embed = discord.Embed(
            title=f"🔍 Quick Augment Search — {len(matches)} Match(es) Found",
            description=f"**Filter:** {criteria_text}\n**Source:** `{source_label}` *(Sorted cheapest first)*",
            color=discord.Color.teal(),
            timestamp=datetime.now(timezone.utc),
        )

        for idx, m in enumerate(matches[:8], start=1):
            aug = m["aug"]
            cost_str = MarketLiveEngineMixin._format_currency(m["cost"])
            prim_text = aug["primary"] or "N/A"
            sec_text = " • ".join(aug["secondaries"]) if aug["secondaries"] else "None"
            embed.add_field(
                name=f"#{idx} {m['item_name']} — **{cost_str}**",
                value=(
                    f"• **Primary:** `{prim_text}`\n"
                    f"• **Sub ({len(aug['secondaries'])}):** `{sec_text}`\n"
                    f"• **Shop:** `{m['shop_name']}` • Seller: `{m['owner']}` • `{m['map']}`"
                ),
                inline=False,
            )

        cheapest_shop = matches[0].get("shop_name", "")
        if cheapest_shop:
            embed.add_field(
                name="⌨️ Quick Copy (Cheapest Match)",
                value=f"```/shop {cheapest_shop}```",
                inline=False,
            )

        if len(matches) > 8:
            embed.set_footer(text=f"Showing top 8 cheapest out of {len(matches)} matching listings.")
        else:
            embed.set_footer(text="Shortcuts: at, hp, sk, cd, de, ds, ht, ele, fire, dark, earth, thunder")

        await interaction.followup.send(embed=embed, ephemeral=True)


class AugmentQuickSearchView(discord.ui.View):
    """Interactive On-Demand Quick Augment Search builder."""

    def __init__(self, cog: MarketLiveEngineMixin, user_id: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.selected_sets: list[str] = []
        self.selected_slots: list[int] = []

        set_select = discord.ui.Select(
            placeholder="1️⃣ Select Set(s) (up to 3 — leave untouched = Any Set)",
            min_values=1,
            max_values=3,
            options=[
                discord.SelectOption(label="AT (Attack)", value="AT"),
                discord.SelectOption(label="HP (Max HP)", value="HP"),
                discord.SelectOption(label="SK (Skill)", value="SK"),
                discord.SelectOption(label="CD (Crit Damage)", value="CD"),
                discord.SelectOption(label="SS (Skill / Special)", value="SS"),
                discord.SelectOption(label="DE (Defense)", value="DE"),
                discord.SelectOption(label="DS (Max DS)", value="DS"),
            ],
            row=0,
        )
        set_select.callback = self._on_set_change
        self.add_item(set_select)

        slot_select = discord.ui.Select(
            placeholder="2️⃣ Select Slot(s) (leave untouched = Any Slot)",
            min_values=1,
            max_values=6,
            options=[discord.SelectOption(label=f"Slot {i}", value=str(i)) for i in range(1, 7)],
            row=1,
        )
        slot_select.callback = self._on_slot_change
        self.add_item(slot_select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("⛔ This panel belongs to another user.", ephemeral=True)
            return False
        return True

    async def _on_set_change(self, interaction: discord.Interaction):
        self.selected_sets = list(interaction.data.get("values", []))
        await interaction.response.defer()

    async def _on_slot_change(self, interaction: discord.Interaction):
        self.selected_slots = sorted(int(v) for v in interaction.data.get("values", []))
        await interaction.response.defer()

    @discord.ui.button(label="Next: Enter Stats & Search 🔍", style=discord.ButtonStyle.success, row=2)
    async def search_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_AugmentQuickSearchModal(self))
