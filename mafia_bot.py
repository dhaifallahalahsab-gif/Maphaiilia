"""
Mafia Telegram Bot
==================
Python 3.11+
Dependencies: python-telegram-bot==22.7

Setup:
1) Create a bot with @BotFather and enable Inline Mode using /setinline.
2) Set inline feedback using /setinlinefeedback (choose "all" if BotFather offers it).
3) Install: pip install -r requirements.txt
4) Set BOT_TOKEN environment variable.
5) Run: python mafia_bot.py

The challenge is published through Telegram Inline Mode. The bot does not need
to be added to the destination group/channel. Players join directly through inline callback buttons. Gameplay actions, role reveals, voting and night choices are
then performed on the published inline message using callback popups/buttons.

Important Telegram limitation:
A popup (answerCallbackQuery) is private to the person who pressed the button,
but it is not a private chat message. The shared inline message itself is visible
to everyone. Never put secret roles or secret choices in its public text.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from functools import wraps
import json
import logging
import math
import os
import secrets
import sqlite3
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from dotenv import load_dotenv

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ChatType
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
)

load_dotenv()  # Load local .env without requiring shell environment setup.

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_CHAT_ID = os.getenv("OWNER_CHAT_ID", "").strip()
BOT_CHANNEL_URL = "https://t.me/maphiaaacanalll"
DB_PATH = os.getenv("MAFIA_DB", "mafia.sqlite3")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PHASE_SECONDS = 30
REVEAL_SECONDS = 10
MIN_PLAYERS = 5
MAX_PLAYERS = 25
DEFAULT_PLAYER_LIMIT = 20
PLAYER_LIMITS = (15, 20, 25)

def player_limit(game: dict) -> int:
    return game.get("player_limit", DEFAULT_PLAYER_LIMIT)
ROLE_SNIPER = "sniper"
ROLE_CIVILIAN = "civilian"
SNIPER_NIGHTS = 3

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("mafia")


def now() -> int:
    return int(time.time())


class Store:
    def __init__(self, path: str, database_url: str = ""):
        self.remote = bool(database_url)
        if self.remote:
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(database_url, row_factory=dict_row, connect_timeout=10, autocommit=True)
        else:
            self.conn = sqlite3.connect(path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS games (
                id TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                updated INTEGER NOT NULL
            )
        """)
        self.conn.commit()
        self.lock = asyncio.Lock()

    def execute(self, sql, params=()):
        if self.remote and self.conn.closed:
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10, autocommit=True)
        return self.conn.execute(sql.replace("?", "%s") if self.remote else sql, params)

    async def save(self, game: dict[str, Any]) -> None:
        async with self.lock:
            self.execute(
                "INSERT INTO games(id,data,updated) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated=excluded.updated",
                (game["id"], json.dumps(game, ensure_ascii=False), now()),
            )
            self.conn.commit()

    async def get(self, game_id: str) -> dict[str, Any] | None:
        async with self.lock:
            row = self.execute("SELECT data FROM games WHERE id=?", (game_id,)).fetchone()
        return json.loads(row["data"]) if row else None

    async def all_games(self) -> list[dict[str, Any]]:
        async with self.lock:
            rows = self.execute("SELECT data FROM games").fetchall()
        return [json.loads(r["data"]) for r in rows]


store = Store(DB_PATH, DATABASE_URL)
timer_tasks: dict[str, asyncio.Task] = {}
state_lock = asyncio.Lock()


def serialized(handler):
    @wraps(handler)
    async def wrapped(update, context):
        async with state_lock:
            return await handler(update, context)
    return wrapped


def player_name(user) -> str:
    name = " ".join(x for x in [user.first_name, user.last_name] if x).strip()
    return name or (f"@{user.username}" if user.username else f"لاعب {user.id}")


def escape_name(value: str) -> str:
    # Telegram HTML escaping
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


owner_tasks: set[asyncio.Task] = set()
owner_result_tasks: dict[str, asyncio.Task] = {}


def owner_notice(context, text: str) -> None:
    """Best-effort private operational alert; never block game actions."""
    if not OWNER_CHAT_ID.isdecimal() or int(OWNER_CHAT_ID) <= 0:
        return
    async def send():
        try:
            await context.bot.send_message(chat_id=int(OWNER_CHAT_ID), text=text,
                                           connect_timeout=5, read_timeout=10, write_timeout=10, pool_timeout=5)
        except Exception:
            log.warning("Owner notification could not be delivered", exc_info=True)
    task = asyncio.create_task(send())
    owner_tasks.add(task)
    task.add_done_callback(owner_tasks.discard)


def owner_user_text(user, fallback="") -> str:
    name = player_name(user) if hasattr(user, "first_name") else fallback
    username = getattr(user, "username", None)
    return f"👤 الاسم: {name}\n🔗 المعرف: " + (f"@{username}" if username else "غير متاح")


def owner_time() -> str:
    return datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M (UTC+3)")


def notify_game_start(context, game, user):
    owner_notice(context, f"🎮 تم بدء تحدي المافيا\n{owner_user_text(user, game['creator_name'])}\n👥 عدد المشاركين: {len(game['players'])}\n📅 الوقت: {owner_time()}")


async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat and update.effective_chat.type == "private" and update.effective_user and update.message:
        await update.message.reply_text(f"معرّف حسابك: {update.effective_user.id}")


def alive_players(game: dict) -> list[dict]:
    return [p for p in game["players"] if p.get("alive", True)]


def player_by_id(game: dict, uid: int) -> dict | None:
    return next((p for p in game["players"] if p["id"] == uid), None)


def vote_list(votes):
    # Older saved games stored one target per voter; preserve those votes.
    return list(votes.values()) if isinstance(votes, dict) else list(votes)


def add_vote(votes, target_id: int) -> list[int]:
    result = vote_list(votes)
    result.append(target_id)
    return result



def mafia_plurality_target(game: dict) -> int | None:
    """Count every valid press, without requiring agreement or participation."""
    living = {p["id"] for p in alive_players(game)}
    counts: dict[int, int] = {}
    for target in vote_list(game.get("night_actions", {}).get("kill", [])):
        if target in living:
            counts[target] = counts.get(target, 0) + 1
    if not counts:
        return None
    highest = max(counts.values())
    leaders = [target for target, count in counts.items() if count == highest]
    if len(leaders) == 1:
        return leaders[0]
    # Break a night tie only among the tied members of the civilian team.
    civilian_ids = {p["id"] for p in alive_players(game) if p.get("role") != "mafia"}
    eligible = [target for target in leaders if target in civilian_ids]
    return secrets.choice(eligible) if eligible else None


def role_counts(n: int) -> dict[str, int]:
    mafia = min(5, (n + 4) // 5)
    police = 1 if n >= 5 else 0
    doctor = 1 if n >= 6 else 0
    sniper = 1 if n >= 5 else 0
    # Keep at least one non-mafia player.
    while mafia + police + doctor + sniper >= n:
        if doctor:
            doctor = 0
        elif police:
            police = 0
        else:
            mafia = max(1, mafia - 1)
    return {"mafia": mafia, "police": police, "doctor": doctor, "sniper": sniper, "civilian": n-mafia-police-doctor-sniper}


def role_label(role: str) -> str:
    return {
        "mafia": "🔪 أنت من المافيا",
        "police": "انت الشرطي",
        "doctor": "🩺 أنت الطبيب",
        "civilian": "دورك مدني",
        "sniper": "أنت قناص 🎯",
    }.get(role, "دور غير معروف")


def public_role(role: str) -> str:
    return {
        "mafia": "🕵️ مافيا",
        "police": "👮 شرطي",
        "doctor": "👨‍⚕️ طبيب",
        "civilian": "👤 مدني",
        "sniper": "قناص 🎯",
    }.get(role, "دور غير معروف")


def role_description(role: str) -> str:
    return {
        "mafia": "هدفك التخلص من بقية اللاعبين. تظهر أسماء فريقك عند الضغط على معرفة دورك.",
        "police": "مهمتك التحقيق مع الاعضاء للتأكد إذا كان مافيا أم لا",
        "doctor": "اختر لاعباً لحمايته أثناء الليل. يمكنك حماية نفسك.",
        "sniper": "رصاصة واحدة خلال أول 3 ليالٍ. إصابة المافيا تبقيك حياً، وإصابة أحد المدنيين أو انتهاء المهلة تقتلك.",
        "civilian": "احتفظ بالسر المافيا لا يمردغوك",
    }.get(role, "")


def display_role(player: dict) -> str:
    return player.get("original_role", player.get("role", ""))


def status_icon(player: dict) -> str:
    return "🟢" if player.get("alive", True) else "💀"


def highlighted_name(name: str) -> str:
    return f"🔴 <b>{escape_name(name)}</b>"


def elimination_announcement(player: dict, phase: str, *, formatted: bool = False) -> str:
    name = escape_name(player["name"]) if formatted else player["name"]
    headline_name = highlighted_name(player["name"]) if formatted else name
    role = display_role(player)
    if role == ROLE_SNIPER and phase == "day":
        return f"💔 تم قتل {headline_name} وطلع قناص 🎯"
    label = {"mafia": "مافيا", "doctor": "طبيب", "police": "شرطي", "civilian": "مدني", "sniper": "قناص 🎯"}[role]
    headline = (f"🔪 المافيا قتلت {headline_name} وطلع {label}!" if phase == "night"
                else f"⚖️ تم إعدام {headline_name} وطلع {label}!")
    jokes = {
        "mafia": f"انتهت مسيرة {name} الإجرامية بنهاية مأساوية! 😂",
        "doctor": f"انتهت المناوبة الطبية للدكتور {name} بطريقة مأساوية! 😔\nكان يعالج الجميع، لكن هذه المرة ما قدر يعالج نفسه! 💔",
        "police": f"تم اغتيال الشرطي {name} وإلحاقه بقافلة الشهداء! 🥀 كان يطارد المافيا، وفي النهاية المافيا اصطادته! 🤣",
        "sniper": f"انتهت مهمة القناص {name}!",
        "civilian": f"تم التضحيه بالمواطن المسكين {name}!\nكان يشك في الكل لكنه ما شك في اللي قتله! 🤣💔",
    }
    if phase == "sniper":
        return f"🎯 القناص قتل {headline_name} وطلع مافيا!\n\n{jokes[role]}"
    # Do not attribute a daytime execution to the mafia.
    joke = jokes[role] if phase == "night" or role == "mafia" else ""
    return headline + ("\n\n" + joke if joke else "")


def eliminate(game: dict, victim: dict, phase: str) -> bool:
    if not victim.get("alive", True):
        return False
    victim["alive"] = False
    victim["eliminated_by"] = phase
    game["last_event"] = elimination_announcement(victim, phase)
    game["last_event_html"] = elimination_announcement(victim, phase, formatted=True)
    return True


# Directional marks are plain Unicode, supported in Telegram HTML messages.
_RLM = "\u200f"
_FSI = "\u2068"
_PDI = "\u2069"
_RESULT_NAME_CONTROLS = dict.fromkeys(map(ord, "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"))


def final_player_line(index: int, player: dict, *, show_role: bool = True, name_limit: int = 60) -> str:
    # Keep the English label and each player name isolated in an RTL paragraph.
    name = " ".join(player["name"].translate(_RESULT_NAME_CONTROLS).split())
    if len(name) > name_limit:
        name = name[:name_limit-1] + "…"
    state = "حي" if player.get("alive", True) else "قتيل"
    suffix = f" | {public_role(display_role(player))} | {state}" if show_role else ""
    prefix = f"\u2066{index}- Player :\u2069"
    return (f"{_RLM}{prefix} {_FSI}{escape_name(name)}{_PDI} "
            f"{status_icon(player)}{suffix}{_RLM}")


def final_quote(entries: list[str]) -> str:
    tag = "<blockquote expandable>" if len(entries) > 3 else "<blockquote>"
    return tag + ("\n".join(entries) or f"{_RLM}لا يوجد لاعبون") + "</blockquote>"


def final_results_text(game: dict, name_limit: int = 60) -> str:
    players = game["players"]
    winner = game.get("winner_text", "")
    lines = ["<b>꧁༺ 🏁 انتهت لعبة المافيا 🏁 ༻꧂</b>", ""]
    if game.get("last_event"):
        lines.extend([game.get("last_event_html", escape_name(game["last_event"])), ""])
    lines.extend([f"🏆 <b>فاز {escape_name(winner)}</b>", ""])
    if game.get("end_reason") and winner != "فريق المافيا":
        lines.extend([escape_name(game["end_reason"]), ""])
    teams = {
        "فريق المافيا": [p for p in players if display_role(p) == "mafia"],
        "فريق المدنيين": [p for p in players if display_role(p) != "mafia"],
    }
    for team_name in sorted(teams, key=lambda name: name != winner):
        team = teams[team_name]
        title = (f"✅ الفائزون ({team_name}) 🏆🥇"
                 if team_name == winner else f"❌ الخاسرون ({team_name})")
        lines.append(f"{_RLM}<b>{title} :</b>{_RLM}")
        lines.extend([final_quote([final_player_line(i, p, show_role=False, name_limit=name_limit)
                                   for i, p in enumerate(team, 1)]), ""])
    lines.append(f"{_RLM}<b>📋 أدوار الجميع :</b>{_RLM}")
    lines.extend([final_quote([final_player_line(i, p, name_limit=name_limit) for i, p in enumerate(players, 1)]), ""])
    lines.append("⊰᯽⊱┈❊ مبروك للفريق الفائز ❊┈⊰᯽⊱")
    text = "\n".join(lines)
    # Telegram allows 4096 characters after HTML parsing. Count UTF-16 units
    # conservatively, including direction controls, to handle emoji-heavy names.
    import html, re
    visible = html.unescape(re.sub(r"<[^>]+>", "", text))
    if len(visible.encode("utf-16-le")) // 2 > 4096 and name_limit > 8:
        return final_results_text(game, max(8, name_limit - 8))
    return text


def game_text(game: dict) -> str:
    players = game["players"]
    lines = ["🎭 <b>تحدي المافيا</b>"]
    lines.append(f"👑 بدأ التحدي بواسطة: <b>{escape_name(game['creator_name'])}</b>")
    lines.append("")
    n = len(players)
    status = game["status"]
    if status == "open":
        lines.append(f"👥 عدد المشاركين: {n}/{player_limit(game)}")
        player_list = "\n".join(
            f"{i}- Player : {escape_name(p['name'])} {status_icon(p)}"
            for i, p in enumerate(players, start=1)
        )
        if player_list:
            lines.append(f"<blockquote expandable>{player_list}</blockquote>")
        lines.append("")
        lines.append(f"الحد الأدنى للبدء: {MIN_PLAYERS} لاعبين")
        lines.append("👑 يمكن لمنشئ التحدي تحديد الحد الأقصى من الأزرار.")
        lines.append("📝 الأدوار: مافيا وشرطي وطبيب وقناص ومدنيون.")
        lines.append("اكتشفوا المافيا قبل أن تكشفكم!")
        lines.append("")
        lines.append("👇 اضغط انضمام للمشاركة في التحدي.")
    elif status == "running" and game.get("phase") == "reveal":
        player_list = "\n".join(
            f"{i}- Player : {escape_name(p['name'])} {status_icon(p)}"
            for i, p in enumerate(players, start=1)
        )
        return ("🕵️ <b>لعبة المافيا بدأت 🌙</b>\n\n"
                f"<blockquote expandable>{player_list}</blockquote>\n\n"
                + ("🔄 تم استئناف التحدي.\n" if game.get("resumed") else "") + f"⏳ اضغط على الزر أدناه لمعرفة دورك السري ({REVEAL_SECONDS} ثوانٍ):")
    elif status == "running":
        phase = game.get("phase", "night")
        round_no = game.get("round", 1)
        icon = "🌙" if phase == "night" else "☀️"
        heading = "مرحلة الليل" if phase == "night" else "مرحلة التصويت"
        lines = [f"<b>{icon} الجولة {round_no} - {heading}</b>", ""]
        if game.get("resumed"):
            lines.extend(["🔄 تم استئناف التحدي بعد توقف البوت.", ""])
        if game.get("last_event"):
            lines.extend([game.get("last_event_html", escape_name(game["last_event"])), ""])
        player_list = "\n".join(
            f"{i}- Player : {escape_name(p['name'])} {status_icon(p)}"
            for i, p in enumerate(players, start=1)
        )
        lines.extend(["قائمة اللاعبين:", f"<blockquote expandable>{player_list}</blockquote>", ""])
        if phase == "night":
            lines.append("📝 اختر شخصاً من القائمة أدناه:")
        else:
            lines.append("📝 صوّت على من تشتبه به:")
        lines.append(f"⏳ مدة المرحلة: {PHASE_SECONDS} ثانية")
    else:
        return final_results_text(game)
    return "\n".join(lines)


def keyboard_for(game: dict) -> InlineKeyboardMarkup:
    gid = game["id"]
    rows: list[list[InlineKeyboardButton]] = []
    if game["status"] == "open":
        count = len(game["players"])
        rows.append([InlineKeyboardButton(f"انضمام ({count}/{player_limit(game)})", style="primary", callback_data=f"j|{gid}")])
        if not game.get("player_limit_locked", False):
            rows.append([InlineKeyboardButton(("✓ " if limit == player_limit(game) else "") + f"{limit} لاعب", style="primary", callback_data=f"limit|{gid}|{limit}") for limit in PLAYER_LIMITS])
        rows.append([InlineKeyboardButton("بدء التحدي", style="primary", callback_data=f"b|{gid}")])
    elif game["status"] == "running":
        phase = game.get("phase")
        if phase != "reveal":
            for p in alive_players(game):
                rows.append([InlineKeyboardButton(("👤 " if phase == "night" else "☠️ ") + p["name"][:60], style="primary", callback_data=f"x|{gid}|{p['id']}|{game['round']}|{phase}")])
        rows.append([InlineKeyboardButton("👁 إظهار دوري السري", style="primary", callback_data=f"r|{gid}")])
    elif game["status"] == "finished" and BOT_CHANNEL_URL.startswith("https://t.me/") and len(BOT_CHANNEL_URL) > len("https://t.me/"):
        rows.append([InlineKeyboardButton("📢 قناة البوت الرسمية", style="primary", url=BOT_CHANNEL_URL)])
    return InlineKeyboardMarkup(rows)


async def publish_or_edit(context: ContextTypes.DEFAULT_TYPE, game: dict) -> bool:
    markup = keyboard_for(game)
    text = game_text(game)
    inline_id = game.get("inline_message_id")
    destination = ({"inline_message_id": inline_id} if inline_id else
                   {"chat_id": game["chat_id"], "message_id": game["message_id"]}
                   if game.get("chat_id") and game.get("message_id") else None)
    if destination:
        # A timed-out edit may already have reached Telegram. Retry the exact
        # same payload; "message is not modified" confirms it is already visible.
        for attempt in range(3):
            try:
                await context.bot.edit_message_text(
                    **destination,
                    text=text,
                    reply_markup=markup,
                    parse_mode="HTML",
                    connect_timeout=15,
                    read_timeout=20,
                    write_timeout=20,
                    pool_timeout=10,
                )
                return True
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return True
                transient = type(exc).__name__ in ("TimedOut", "NetworkError", "TimeoutError")
                if not transient or attempt == 2:
                    log.exception("Could not edit inline message for %s (attempt %s)", game["id"], attempt + 1)
                    break
                log.warning("Temporary edit failure for %s (attempt %s): %s", game["id"], attempt + 1, type(exc).__name__)
                await asyncio.sleep(1 + attempt)
    return False


def notify_owner_result(context, game: dict) -> None:
    """Send the same public final card privately, without blocking the game."""
    gid = game["id"]
    if not OWNER_CHAT_ID.isdecimal() or int(OWNER_CHAT_ID) <= 0:
        return
    if game.get("status") != "finished" or not game.get("owner_result_pending"):
        return
    if gid in owner_result_tasks:
        return
    async def send():
        try:
            await context.bot.send_message(
                chat_id=int(OWNER_CHAT_ID), text=game_text(game),
                reply_markup=keyboard_for(game), parse_mode="HTML",
                connect_timeout=5, read_timeout=10, write_timeout=10, pool_timeout=5)
            async with state_lock:
                current = await store.get(gid)
                if current and current.get("owner_result_pending"):
                    current["owner_result_pending"] = False
                    current["owner_result_sent"] = True
                    await store.save(current)
        except Exception:
            log.warning("Owner final result could not be delivered for %s; pending for restart", gid, exc_info=True)
    task = asyncio.create_task(send())
    owner_result_tasks[gid] = task
    owner_tasks.add(task)
    def cleanup(done):
        owner_tasks.discard(done)
        owner_result_tasks.pop(gid, None)
    task.add_done_callback(cleanup)


def install_timer(gid, coroutine):
    old = timer_tasks.pop(gid, None)
    if old and old is not asyncio.current_task() and not old.done():
        old.cancel()
    timer_tasks[gid] = asyncio.create_task(coroutine)


async def schedule_phase(context, game: dict) -> bool:
    """Commit state before publishing; start clock only after successful edit."""
    gid = game["id"]
    game["deadline"] = None
    game["pending_publish"] = True
    await store.save(game)
    if not await publish_or_edit(context, game):
        async def retry():
            await asyncio.sleep(5)
            async with state_lock:
                current = await store.get(gid)
                if current and current.get("pending_publish"):
                    await schedule_phase(context, current)
        install_timer(gid, retry())
        return False
    game["pending_publish"] = False
    if game["status"] == "finished":
        if not game.get("owner_result_sent"):
            game["owner_result_pending"] = True
        await store.save(game)
        notify_owner_result(context, game)
        old = timer_tasks.pop(gid, None)
        if old and old is not asyncio.current_task() and not old.done():
            old.cancel()
        return True
    duration = REVEAL_SECONDS if game.get("phase") == "reveal" else PHASE_SECONDS
    deadline = time.time() + duration
    game["deadline"] = deadline
    await store.save(game)

    async def waiter():
        try:
            await asyncio.sleep(max(0, deadline - time.time()))
            async with state_lock:
                current = await store.get(gid)
                if not current or current["status"] != "running" or current.get("deadline") != deadline:
                    return
                await resolve_phase(context, current)
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("Phase timer failed for game %s", gid)
    install_timer(gid, waiter())
    return True


def assign_roles(game: dict) -> None:
    counts = role_counts(len(game["players"]))
    roles: list[str] = []
    for role in ("mafia", "police", "doctor", "sniper", "civilian"):
        roles.extend([role] * counts[role])
    secrets.SystemRandom().shuffle(roles)
    for player, role in zip(game["players"], roles):
        player["role"] = role
        player["original_role"] = role
        player["alive"] = True
        if role == ROLE_SNIPER:
            player["sniper_used"] = False
            player["sniper_nights"] = 0


def end_game(game: dict, winner: str, reason: str) -> None:
    game["status"] = "finished"
    game["phase"] = "finished"
    game["winner_text"] = winner
    game["end_reason"] = reason
    game["deadline"] = None


def check_winner(game: dict) -> bool:
    living = alive_players(game)
    mafia = sum(1 for p in living if p["role"] == "mafia")
    others = len(living) - mafia
    if mafia == 0:
        end_game(game, "فريق المدنيين", "تم التخلص من جميع أفراد المافيا.")
        return True
    if mafia >= others:
        end_game(game, "فريق المافيا", "")
        return True
    return False


async def begin_game(context: ContextTypes.DEFAULT_TYPE, game: dict) -> bool:
    if not MIN_PLAYERS <= len(game["players"]) <= player_limit(game):
        return False
    # Persist roles before editing; retry the same state if the edit fails.
    game = json.loads(json.dumps(game, ensure_ascii=False))
    assign_roles(game)
    game["status"] = "running"
    game["phase"] = "reveal"
    game["round"] = 1
    game["night_votes"] = {}
    game["day_votes"] = []
    game["night_actions"] = {"kill": [], "protect": {}, "investigate": {}, "sniper": {}}
    await schedule_phase(context, game)
    return True


def resolve_sniper(game: dict, actions: dict) -> tuple[list[str], list[str]]:
    """Resolve after mafia/protection, before checking team victory."""
    events = []
    formatted_events = []
    for sniper in alive_players(game):
        if sniper.get("role") != ROLE_SNIPER or sniper.get("sniper_used"):
            continue
        sniper["sniper_nights"] = sniper.get("sniper_nights", 0) + 1
        target_id = actions.get("sniper", {}).get(str(sniper["id"]))
        target = player_by_id(game, target_id) if target_id is not None else None
        # A target already eliminated by the mafia cannot be shot again.
        if target and target.get("alive", True) and target["id"] != sniper["id"]:
            sniper["sniper_used"] = True
            if target["role"] == "mafia":
                eliminate(game, target, "sniper")
                events.append(game["last_event"])
                formatted_events.append(game["last_event_html"])
                sniper["original_role"] = ROLE_SNIPER
                sniper["role"] = ROLE_CIVILIAN
            else:
                sniper["alive"] = False
                sniper["eliminated_by"] = "sniper_miss"
                events.append(f"💥 تم قتل القناص ({sniper['name']}) لمحاولته قتل مدني ({target['name']})!")
                formatted_events.append(f"💥 تم قتل القناص ({highlighted_name(sniper['name'])}) لمحاولته قتل مدني ({escape_name(target['name'])})!")
        elif sniper["sniper_nights"] >= SNIPER_NIGHTS:
            sniper["alive"] = False
            sniper["eliminated_by"] = "sniper_expired"
            events.append(f"⏰ لم يستخدم القناص ({sniper['name']}) رصاصته خلال 3 جولات، لذا انتهى دوره وتوفي!")
            formatted_events.append(f"⏰ لم يستخدم القناص ({highlighted_name(sniper['name'])}) رصاصته خلال 3 جولات، لذا انتهى دوره وتوفي!")
    return events, formatted_events


async def resolve_phase(context: ContextTypes.DEFAULT_TYPE, game: dict) -> None:
    gid = game["id"]
    if game["status"] != "running":
        return
    # Reject stale timer/event snapshots, including after a restart.
    current = await store.get(gid)
    if not current or any(current.get(k) != game.get(k) for k in ("status", "phase", "round", "deadline")):
        return
    game = current
    if game.get("pending_publish"):
        return
    game.pop("resumed", None)
    if game["phase"] == "reveal":
        game["phase"] = "night"
        await schedule_phase(context, game)
        return
    game.pop("last_event_html", None)
    if game["phase"] == "night":
        actions = game.get("night_actions", {})
        protect = actions.get("protect", {})
        target_id = mafia_plurality_target(game)
        protected_id = next(iter(protect.values()), None)
        game["last_event"] = "مرّت الليلة دون خروج لاعب."
        if target_id:
            victim = player_by_id(game, target_id)
            if victim and victim.get("alive", True):
                if target_id == protected_id:
                    game["last_event"] = "🔪 المافيا حاولت قتل الضحية، لكن الطبيب عالجها! 🩺❤️"
                    game["last_event_html"] = game["last_event"]
                else:
                    eliminate(game, victim, "night")
        mafia_event = game["last_event"]
        mafia_event_html = game.get("last_event_html", escape_name(mafia_event))
        sniper_events, sniper_html = resolve_sniper(game, actions)
        if sniper_events:
            game["last_event"] = "\n\n".join(([mafia_event] if mafia_event != "مرّت الليلة دون خروج لاعب." else []) + sniper_events)
            game["last_event_html"] = "\n\n".join(([mafia_event_html] if mafia_event != "مرّت الليلة دون خروج لاعب." else []) + sniper_html)
        if check_winner(game):
            await schedule_phase(context, game)
            return
        game["phase"] = "day"
        game["day_votes"] = []
    else:
        game["last_event"] = "لم يخرج أي لاعب خلال التصويت."
        votes = game.get("day_votes", [])
        counts: dict[str, int] = {}
        for target in vote_list(votes):
            counts[str(target)] = counts.get(str(target), 0) + 1
        if counts:
            max_votes = max(counts.values())
            leaders = [int(k) for k, v in counts.items() if v == max_votes]
            if len(leaders) == 1:
                victim = player_by_id(game, leaders[0])
                if victim and victim.get("alive", True):
                    eliminate(game, victim, "day")
            else:
                game["last_event"] = "حدث تعادل في التصويت، ولم يخرج أي لاعب."
        else:
            game["last_event"] = "لم تصل أصوات خلال هذه الجولة."
        if check_winner(game):
            await schedule_phase(context, game)
            return
        game["phase"] = "night"
        game["round"] = game.get("round", 1) + 1
        game["night_actions"] = {"kill": [], "protect": {}, "investigate": {}, "sniper": {}}

    await schedule_phase(context, game)


@serialized
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message or update.effective_chat.type != ChatType.PRIVATE:
        return
    owner_notice(context, f"🔔 عضو دخل البوت\n{owner_user_text(user)}\n📅 الوقت: {owner_time()}")
    if context.args and context.args[0].startswith("join_"):
        gid = context.args[0][5:]
        game = await store.get(gid)
        if not game or game["status"] != "open":
            await update.message.reply_text("هذا التحدي غير متاح للانضمام حالياً.")
            return
        if player_by_id(game, user.id):
            await update.message.reply_text("أنت منضم بالفعل إلى هذا التحدي.")
            return
        if len(game["players"]) >= player_limit(game):
            await update.message.reply_text("اكتمل العدد الأقصى للاعبين.")
            return
        game["players"].append({"id": user.id, "name": player_name(user)[:60], "alive": True})
        await store.save(game)
        await update.message.reply_text(
            f"تم انضمامك إلى تحدي المافيا بنجاح.\n"
            f"عدد اللاعبين: {len(game['players'])}/{player_limit(game)}\n"
            "انتظر حتى يبدأ منشئ التحدي اللعبة."
        )
        await publish_or_edit(context, game)
        return

    await update.message.reply_text(
        "أهلاً بك في بوت لعبة المافيا 🎭\n\n"
        "أنشئ تحدياً جديداً، ثم شاركه في مجموعة أو قناة باستخدام Inline Mode.\n"
        "استخدم /new لإنشاء تحدٍّ."
    )


@serialized
async def new_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message or update.effective_chat.type not in ("private", "group", "supergroup"):
        return
    me = await context.bot.get_me()
    gid = secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:9]
    game = {
        "id": gid,
        "creator_id": user.id,
        "creator_name": player_name(user)[:60],
        "bot_username": me.username,
        "players": [{"id": user.id, "name": player_name(user)[:60], "alive": True}],
        "status": "open",
        "player_limit": DEFAULT_PLAYER_LIMIT,
        "player_limit_locked": False,
        "phase": None,
        "created": now(),
        "inline_message_id": None,
    }
    if update.effective_chat.type != "private":
        chat = update.effective_chat
        game.update(chat_id=chat.id)
        await store.save(game)
        msg = await update.message.reply_text(game_text(game) + "\nقد يتلقى مالك البوت إشعاراً باسم منشئ التحدي عند البدء.",
                                               parse_mode="HTML", reply_markup=keyboard_for(game))
        game["message_id"] = msg.message_id
        await store.save(game)
        return
    await store.save(game)
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("نشر التحدي في مجموعة أو قناة 📣", style="primary", switch_inline_query=f"share_{gid}")
    ]])
    await update.message.reply_text(
        f"تم إنشاء التحدي بنجاح.\nمعرّف التحدي: {gid}\n"
        f"أنت أول لاعب: {player_name(user)}\n"
        "اضغط الزر التالي، ثم اختر المجموعة أو القناة، وبعدها اختر بطاقة التحدي لإرسالها.",
        reply_markup=markup,
    )


@serialized
async def inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.inline_query
    if not query:
        return
    raw = query.query.strip()
    if not raw.startswith("share_"):
        await query.answer([], cache_time=0, is_personal=True)
        return
    gid = raw[6:]
    game = await store.get(gid)
    if not game or game["status"] != "open" or query.from_user.id != game["creator_id"] or game.get("inline_message_id"):
        await query.answer([], cache_time=0, is_personal=True)
        return
    result = InlineQueryResultArticle(
        id=f"mafia_{gid}",
        title="🎭 نشر تحدي المافيا",
        description=f"بدأه {game['creator_name']} — {len(game['players'])}/{player_limit(game)} لاعب",
        input_message_content=InputTextMessageContent(
            game_text(game),
            parse_mode="HTML",
        ),
        reply_markup=keyboard_for(game),
    )
    await query.answer([result], cache_time=0, is_personal=True)


@serialized
async def chosen_inline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chosen = update.chosen_inline_result
    if not chosen:
        return
    result_id = chosen.result_id
    if not result_id.startswith("mafia_"):
        return
    gid = result_id[6:]
    game = await store.get(gid)
    if not game or chosen.from_user.id != game["creator_id"] or not chosen.inline_message_id or game.get("inline_message_id"):
        return
    game["inline_message_id"] = chosen.inline_message_id
    await store.save(game)
    await publish_or_edit(context, game)


@serialized
async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data:
        return
    parts = q.data.split("|")
    action = parts[0]
    if len(parts) < 2:
        await q.answer("طلب غير صالح.", show_alert=True)
        return
    gid = parts[1]
    game = await store.get(gid)
    if not game:
        await q.answer("التحدي غير موجود أو انتهى.", show_alert=True)
        return
    user_id = q.from_user.id
    player = player_by_id(game, user_id)
    if game.get("chat_id"):
        message = getattr(q, "message", None)
        if (not message or message.chat.id != game["chat_id"] or
                message.message_id != game.get("message_id")):
            await q.answer("هذه البطاقة ليست البطاقة المعتمدة للتحدي.", show_alert=True)
            return
    else:
        # Bind the first valid inline callback if chosen-inline feedback was missed.
        if not q.inline_message_id:
            await q.answer("استخدم بطاقة التحدي المنشورة.", show_alert=True)
            return
        if not game.get("inline_message_id") and game["status"] == "open" and action in ("j", "b", "limit"):
            if action in ("b", "limit") and user_id != game["creator_id"]:
                await q.answer("منشئ التحدي وحده يستطيع البدء.", show_alert=True)
                return
            game["inline_message_id"] = q.inline_message_id
            await store.save(game)
        if game.get("inline_message_id") != q.inline_message_id:
            await q.answer("هذه البطاقة ليست البطاقة المعتمدة للتحدي.", show_alert=True)
            return
    if action == "limit":
        if user_id != game["creator_id"]:
            await q.answer("منشئ التحدي وحده يستطيع تحديد العدد.", show_alert=True)
            return
        if game["status"] != "open":
            await q.answer("لا يمكن تغيير العدد بعد بدء اللعبة.", show_alert=True)
            return
        if game.get("player_limit_locked", False):
            await q.answer(f"تم تثبيت العدد مسبقاً: {player_limit(game)} لاعب.", show_alert=True)
            await publish_or_edit(context, game)
            return
        if len(parts) != 3 or parts[2] not in tuple(map(str, PLAYER_LIMITS)):
            await q.answer("عدد غير صالح.", show_alert=True)
            return
        limit = int(parts[2])
        if limit < len(game["players"]):
            await q.answer("عدد المشاركين الحالي أكبر من الحد المختار.", show_alert=True)
            return
        game["player_limit"] = limit
        game["player_limit_locked"] = True
        await store.save(game)
        await q.answer(f"تم تحديد الحد الأقصى: {limit} لاعب.")
        await publish_or_edit(context, game)
        return
    if action == "j":
        if game["status"] != "open":
            await q.answer("بدأ التحدي بالفعل أو انتهى.", show_alert=True)
            return
        if player:
            await q.answer("أنت مشارك بالفعل.", show_alert=True)
            return
        if len(game["players"]) >= player_limit(game):
            await q.answer("اكتمل عدد اللاعبين.", show_alert=True)
            return
        game["players"].append({"id": user_id, "name": player_name(q.from_user)[:60], "alive": True})
        await store.save(game)
        await q.answer("تم انضمامك إلى التحدي.", show_alert=True)
        await publish_or_edit(context, game)
        return
    if not player:
        await q.answer("لست مشاركاً في هذا التحدي.", show_alert=True)
        return

    if action == "b":
        if game["status"] != "open":
            await q.answer("اللعبة بدأت بالفعل أو انتهت.", show_alert=True)
            return
        if user_id != game["creator_id"]:
            await q.answer("منشئ التحدي وحده يستطيع بدء اللعبة.", show_alert=True)
            return
        if len(game["players"]) < MIN_PLAYERS:
            await q.answer(f"تحتاج اللعبة إلى {MIN_PLAYERS} لاعبين على الأقل.", show_alert=True)
            return
        # A stale callback acknowledgement must not prevent the game starting.
        try:
            await q.answer("جارٍ بدء اللعبة وتوزيع الأدوار...", show_alert=False)
        except Exception:
            log.exception("Could not acknowledge start callback for %s", gid)
        if not await begin_game(context, game):
            log.warning("Start rejected for %s", gid)
        else:
            notify_game_start(context, game, q.from_user)
        return

    if action == "r":
        if game["status"] != "running":
            await q.answer("لم تبدأ اللعبة بعد.", show_alert=True)
            return
        role = display_role(player)
        if role == "mafia":
            teammates = [p["name"][:25] for p in game["players"] if p.get("role") == "mafia" and p["id"] != user_id]
            message = role_label(role) + "\nاختر ضحيتك ليلاً.\nفريقك: " + ("، ".join(teammates) or "أنت وحدك")
        elif role == ROLE_SNIPER:
            if not player.get("alive", True):
                message = "أنت قناص 🎯\nخرجت من اللعبة."
            elif player.get("sniper_used") or player.get("role") == ROLE_CIVILIAN:
                message = "أنت قناص 🎯\nاستُخدمت رصاصتك. شارك في التصويت كمدني."
            else:
                remaining = max(0, SNIPER_NIGHTS - player.get("sniper_nights", 0))
                message = f"{role_label(role)}\n{role_description(role)}\nالليالي المتبقية: {remaining}"
        else:
            message = f"{role_label(role)}\n\n{role_description(role)}"
        await q.answer(message[:200], show_alert=True)
        return

    if action == "s":
        if game["status"] != "running":
            await q.answer("التحدي ليس قيد اللعب.", show_alert=True)
            return
        remain = max(0, (game.get("deadline") or time.time()) - time.time())
        await q.answer(f"الجولة: {game.get('round',1)}\nالمرحلة: { {'night': 'الليل', 'day': 'التصويت', 'reveal': 'معرفة الأدوار'}.get(game['phase'], '') }\nالوقت المتبقي: {math.ceil(remain)} ثانية", show_alert=True)
        return

    if game["status"] != "running":
        await q.answer("اللعبة ليست قيد التشغيل.", show_alert=True)
        return
    if not player.get("alive", True):
        await q.answer("لقد خرجت من اللعبة.", show_alert=True)
        return

    if action == "n":
        if player["role"] != "mafia":
            await q.answer("هذا الخيار مخصص للمافيا فقط.", show_alert=True)
            return
        teammates = [p["name"] for p in game["players"] if p["role"] == "mafia" and p["id"] != user_id]
        await q.answer(("أعضاء المافيا معك:\n" + ("\n".join(teammates) if teammates else "لا يوجد أعضاء آخرون."))[:200], show_alert=True)
        return

    if action == "v":
        await q.answer("اضغط اسم اللاعب من الأزرار العمودية أسفل بطاقة اللعبة.", show_alert=True)
        return

    if action == "x":
        if game.get("phase") not in ("night", "day"):
            await q.answer("انتظر انتهاء مرحلة معرفة الأدوار.", show_alert=True)
            return
        if len(parts) != 5 or parts[3:] != [str(game.get("round")), game.get("phase")] or time.time() >= (game.get("deadline") or 0):
            await q.answer("انتهت هذه المرحلة. استخدم أزرار الجولة الحالية.", show_alert=True)
            return
        try:
            target_id = int(parts[2])
        except ValueError:
            await q.answer("اختيار غير صالح.", show_alert=True)
            return
        target = player_by_id(game, target_id)
        if not target or not target.get("alive", True):
            await q.answer("هذا اللاعب لم يعد في اللعبة.", show_alert=True)
            return
        # The doctor may protect themselves; all other roles must choose another player.
        if target_id == user_id and not (game["phase"] == "night" and player["role"] == "doctor"):
            await q.answer("لا يمكنك اختيار نفسك.", show_alert=True)
            return

        if game["phase"] == "day":
            # Every valid press adds one vote, including repeated presses.
            game["day_votes"] = add_vote(game.get("day_votes", []), target_id)
            await store.save(game)
            await q.answer("تم التصويت ✅", show_alert=False)
            return

        role = player["role"]
        if role == "mafia":
            # Each valid individual press counts; no team consensus is needed.
            game["night_actions"]["kill"] = add_vote(game["night_actions"].get("kill", []), target_id)
            await store.save(game)
            await q.answer(f"تم اختيار {target['name'][:80]} كضحية للموت 💀", show_alert=False)
            return
        if role == ROLE_SNIPER:
            if player.get("sniper_used") or player.get("sniper_nights", 0) >= SNIPER_NIGHTS:
                await q.answer("انتهت صلاحية رصاصتك.", show_alert=True)
                return
            shots = game["night_actions"].setdefault("sniper", {})
            if str(user_id) in shots:
                await q.answer("تم تسجيل هدفك بالفعل لهذه الليلة.", show_alert=True)
                return
            shots[str(user_id)] = target_id
            await store.save(game)
            await q.answer(f"🎯 تم اختيار {target['name'][:80]}. تُنفذ الطلقة في نهاية الليل.", show_alert=True)
            return
        if role == "doctor":
            game["night_actions"]["protect"][str(user_id)] = target_id
            await store.save(game)
            await q.answer("تم تسجيل اختيار الحماية.", show_alert=True)
            return
        if role == "police":
            investigations = game["night_actions"].setdefault("investigate", {})
            previous = investigations.get(str(user_id), [])
            # Older saved games used a single target ID instead of a list.
            checked = previous if isinstance(previous, list) else [previous]
            # Odd rounds allow one investigation; even rounds allow two in large games.
            limit = 2 if len(game["players"]) > 15 and game.get("round", 1) % 2 == 0 else 1
            if len(checked) >= limit:
                await q.answer("استخدمت جميع فرص التحقيق في هذه الليلة بالفعل.", show_alert=True)
                return
            if target_id in checked:
                await q.answer("حققت مع هذا اللاعب بالفعل. اختر لاعباً آخر.", show_alert=True)
                return
            result = public_role(display_role(target))
            investigations[str(user_id)] = checked + [target_id]
            await store.save(game)
            remaining = limit - len(checked) - 1
            await q.answer(f"👮 نتيجة التحقيق\nاللاعب: {target['name'][:80]}\nالدور الحقيقي: {result}\nالفرص المتبقية: {remaining}", show_alert=True)
            return
        await q.answer("ليس لديك اختيار ليلي. انتظر مرحلة التصويت.", show_alert=True)
        return

    if action == "team":
        if player["role"] != "mafia":
            await q.answer("هذا الخيار مخصص للمافيا فقط.", show_alert=True)
            return
        names = [p["name"] for p in game["players"] if p["role"] == "mafia" and p["id"] != user_id]
        await q.answer("أعضاء المافيا:\n" + ("\n".join(names) if names else "لا يوجد أعضاء آخرون."), show_alert=True)
        return

    await q.answer("إجراء غير معروف.", show_alert=True)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Unhandled error", exc_info=context.error)


async def post_init(application: Application) -> None:
    # Restore the exact saved phase, not elapsed phases during downtime.
    for game in await store.all_games():
        if game.get("status") == "running" or game.get("pending_publish"):
            gid = game["id"]
            async def resume(gid=gid):
                try:
                    async with state_lock:
                        current = await store.get(gid)
                        if not current or (current.get("status") != "running" and not current.get("pending_publish")):
                            return
                        if current["status"] == "running":
                            current["resumed"] = True
                        await schedule_phase(application, current)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("Could not resume game %s", gid)
            install_timer(gid, resume())
        elif game.get("status") == "finished" and game.get("owner_result_pending"):
            notify_owner_result(application, game)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("يرجى تعيين متغير البيئة BOT_TOKEN بتوكن البوت من BotFather.")
    if not OWNER_CHAT_ID.isdecimal() or int(OWNER_CHAT_ID) <= 0:
        log.warning("OWNER_CHAT_ID is missing or invalid; private admin alerts disabled")
    app = (Application.builder().token(BOT_TOKEN)
           .connect_timeout(15).read_timeout(20).write_timeout(20).pool_timeout(10)
           .get_updates_connect_timeout(15).get_updates_read_timeout(30)
           .post_init(post_init).build())
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("new", new_cmd))
    app.add_handler(CommandHandler("myid", myid_cmd))
    app.add_handler(InlineQueryHandler(inline_query))
    app.add_handler(ChosenInlineResultHandler(chosen_inline))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_error_handler(error_handler)
    log.info("Mafia bot is starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Mafia Bot is running")


def start_web_server():
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


if __name__ == "__main__":
    threading.Thread(target=start_web_server, daemon=True).start()
    main()
