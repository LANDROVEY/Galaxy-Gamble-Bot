import os
import random
import threading
import asyncio
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import discord
from discord.ext import commands
from discord import app_commands
from flask import Flask, request, redirect, session, render_template_string, abort, jsonify
import requests

# ============================================================
# GALAXY GAMBLE — single-file Discord bot + Flask website
# ============================================================

TOKEN = os.getenv("DISCORD_TOKEN")
CLIENT_ID = os.getenv("CLIENT_ID", "1587314818854158338")
CLIENT_SECRET = os.getenv("CLIENT_SECRET")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
CLIENT_ROLE_ID = int(os.getenv("CLIENT_ROLE_ID", "1584179492463710230"))
BASE_URL = os.getenv("BASE_URL", "https://galaxy-gamble-bot.onrender.com").rstrip("/")
REDIRECT_URI = BASE_URL + "/callback"
FLASK_SECRET = os.getenv("FLASK_SECRET")
DATABASE = os.getenv("GALAXY_GAMBLE_DB", "galaxy_gamble.sqlite3")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from Render environment variables.")
if not CLIENT_SECRET:
    raise RuntimeError("CLIENT_SECRET is missing from Render environment variables.")
if not GUILD_ID:
    raise RuntimeError("GUILD_ID is missing from Render environment variables.")
if not CLIENT_ROLE_ID:
    raise RuntimeError("CLIENT_ROLE_ID is missing from Render environment variables.")
if not FLASK_SECRET:
    raise RuntimeError("FLASK_SECRET is missing. Add a persistent random value in Render.")

# Highest rank first. Keep these IDs in sync with the Galaxy server.
RANKS = [
    {"name": "Co Owner", "id": 1584190238866018334, "chance": 10, "icon": "◆", "color": "#a020f0"},
    {"name": "Moderator", "id": 1584192496857260062, "chance": 15, "icon": "✧", "color": "#c6cbd4"},
    {"name": "Director of Administration", "id": 1587784794492895253, "chance": 17, "icon": "⊹", "color": "#a855f7"},
    {"name": "Head Admin", "id": 1584190621470429234, "chance": 20, "icon": "❖", "color": "#f1d313"},
    {"name": "Administrator", "id": 1587784181814136893, "chance": 22, "icon": "◈", "color": "#a83226"},
    {"name": "Split Manager", "id": 1587785016640016445, "chance": 23, "icon": "✧", "color": "#8b0000"},
    {"name": "Head MM", "id": 1584192056983552081, "chance": 25, "icon": "✦", "color": "#2588c3"},
    {"name": "Senior MM", "id": 1584192177263870083, "chance": 30, "icon": "✦", "color": "#2588c3"},
    {"name": "Junior MM", "id": 1584192342519324732, "chance": 35, "icon": "✦", "color": "#319bd1"},
    {"name": "Starter MM", "id": 1587783845749456947, "chance": 5, "icon": "⌬", "color": "#3498db"},
    {"name": "Ticket Support", "id": 1584192611147710584, "chance": 40, "icon": "◇", "color": "#72c7e8"},
    {"name": "Vouched", "id": 1584192655967920138, "chance": 15, "icon": "✦", "color": "#b98537"},
    {"name": "Notifications", "id": 1584192704206872621, "chance": 40, "icon": "✉", "color": "#087b55"},
    # Perk roles: keep these after Notifications. They are outside the demotion ladder.
    {"name": "VIP", "id": 1587786729723789425, "chance": 10, "icon": "◈", "color": "#808000"},
    {"name": "OG", "id": 1587786409220243456, "chance": 8, "icon": "♛", "color": "#1d2bff"},
]

DISCORD_API = "https://discord.com/api/v10"
RANK_BY_NAME = {r["name"]: i for i, r in enumerate(RANKS)}
# Number of roles in the rank ladder (Co Owner down to Notifications).
LADDER_SIZE = RANK_BY_NAME["Notifications"] + 1
# The only roles players can gamble FOR. Other roles can still be staked.
WINNABLE = ["Starter MM", "Vouched", "VIP", "OG"]

# ---------------- Discord bot ----------------

intents = discord.Intents.default()
intents.members = False
bot = commands.Bot(command_prefix="!", intents=intents)

bot_loop = None
bot_ready = threading.Event()
spin_locks = set()
spin_lock = threading.Lock()


MULTIPLIERS = (2, 3, 5, 10)


def win_chance(target_index, multiplier):
    """Exact win percentage. The roll and the wheel both use this."""
    return max(1.0, RANKS[target_index]["chance"] * 2.0 / multiplier)


def get_guild():
    return bot.get_guild(GUILD_ID)


async def fetch_member(user_id):
    guild = get_guild()
    if guild is None:
        raise RuntimeError("Bot cannot access the configured Galaxy server.")
    return await guild.fetch_member(int(user_id))


def run_discord(coro):
    if not bot_ready.is_set() or bot_loop is None:
        raise RuntimeError("Discord bot is not ready yet.")
    future = asyncio.run_coroutine_threadsafe(coro, bot_loop)
    return future.result(timeout=30)


def has_client_role(member):
    return any(role.id == CLIENT_ROLE_ID for role in member.roles)


def get_member_rank(member):
    """Return the highest Galaxy rank index (smallest index), or None."""
    found = []
    for index, rank in enumerate(RANKS):
        role = member.guild.get_role(rank["id"])
        if role and role in member.roles:
            found.append(index)
    return min(found) if found else None


def eligibility(member):
    """
    Client alone / Client + Notifications only are blocked.
    Client + Vouched or any higher rank are allowed.
    Non-clients with any Galaxy rank are allowed.
    """
    current = get_member_rank(member)
    if current is None:
        return False, None, "You need at least one Galaxy rank."
    if has_client_role(member) and current >= LADDER_SIZE - 1:
        return False, None, "Client + Notifications only cannot gamble. You need Vouched or higher."
    return True, current, None


async def change_rank(member, new_index):
    guild = member.guild
    target = guild.get_role(RANKS[new_index]["id"])
    if target is None:
        raise RuntimeError(f"Discord role is missing: {RANKS[new_index]['name']}")

    rank_roles = [
        role for rank in RANKS
        if (role := guild.get_role(rank["id"])) is not None
    ]
    held_rank_roles = [role for role in rank_roles if role in member.roles]

    # Remove only Galaxy rank roles. The Client role and all unrelated roles stay.
    if held_rank_roles:
        await member.remove_roles(*held_rank_roles, reason="Galaxy Gamble rank update")
    await member.add_roles(target, reason="Galaxy Gamble rank update")


async def change_to_client(member):
    """On a loss from Notifications, replace the final rank with Client."""
    guild = member.guild
    client_role = guild.get_role(CLIENT_ROLE_ID)
    if client_role is None:
        raise RuntimeError("Discord Client role is missing.")
    rank_roles = [
        role for rank in RANKS
        if (role := guild.get_role(rank["id"])) is not None
    ]
    held_rank_roles = [role for role in rank_roles if role in member.roles]
    if held_rank_roles:
        await member.remove_roles(*held_rank_roles, reason="Galaxy Gamble lost at Notifications")
    if client_role not in member.roles:
        await member.add_roles(client_role, reason="Galaxy Gamble lost at Notifications")


async def resolve_stake(member, stake_index, target_index, won):
    """
    Win: swap the staked role for the target. Loss: move the staked role down one rank.
    Returns the index of the role granted, or None if nothing new was granted.
    """
    guild = member.guild
    stake_role = guild.get_role(RANKS[stake_index]["id"])
    if stake_role is None or stake_role not in member.roles:
        raise RuntimeError("The role you selected to stake is no longer in your inventory. Refresh the page.")

    # RANKS is highest first, so one rank down is the next index.
    new_index = target_index if won else stake_index + 1
    new_role = None
    if won or new_index < LADDER_SIZE:
        new_role = guild.get_role(RANKS[new_index]["id"])
        if new_role is None:
            raise RuntimeError(f"Discord role is missing: {RANKS[new_index]['name']}")
        if new_role in member.roles:
            if won:
                raise RuntimeError("You already own that target role. Refresh your inventory.")
            new_role = None  # already owns the rank below, so only the stake is removed

    # Grant first so a permission/API failure cannot destroy the staked role.
    if new_role is not None:
        await member.add_roles(new_role, reason="Galaxy Gamble: spin result")
    try:
        await member.remove_roles(stake_role, reason="Galaxy Gamble: staked role")
    except discord.HTTPException:
        if new_role is not None:
            await member.remove_roles(new_role, reason="Galaxy Gamble: exchange failed, undoing")
        raise
    return new_index if new_role is not None else None


@bot.tree.command(name="gamble", description="Open the Galaxy Gamble website")
async def gamble(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id != GUILD_ID:
        await interaction.followup.send("❌ This command only works in Galaxy.", ephemeral=True)
        return
    try:
        member = await fetch_member(interaction.user.id)
        allowed, _, reason = eligibility(member)
        if not allowed:
            await interaction.followup.send(f"❌ {reason}", ephemeral=True)
            return

        view = discord.ui.View(timeout=300)
        view.add_item(discord.ui.Button(
            label="OPEN GALAXY GAMBLE",
            url=BASE_URL,
            style=discord.ButtonStyle.link,
            emoji="🎰",
        ))
        await interaction.followup.send(
            "🌌 **GALAXY GAMBLE**\nYour Galaxy rank has been checked.\n\n"
            "Open the website and sign in with Discord to play.",
            view=view,
            ephemeral=True,
        )
    except Exception as exc:
        print("Gamble command verification error:", repr(exc))
        await interaction.followup.send(
            "❌ I couldn't verify your Galaxy account. Try again in a moment.",
            ephemeral=True,
        )


@bot.event
async def on_ready():
    global bot_loop
    bot_loop = asyncio.get_running_loop()
    try:
        guild = discord.Object(id=GUILD_ID)
        bot.tree.copy_global_to(guild=guild)
        synced = await bot.tree.sync(guild=guild)
        print(f"Synced {len(synced)} slash commands to Galaxy.")
    except Exception as exc:
        print("Slash command sync error:", repr(exc))
    bot_ready.set()
    print(f"Galaxy Gamble bot online as {bot.user}")


# ---------------- SQLite history ----------------

def db():
    conn = sqlite3.connect(DATABASE, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS spin_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                target TEXT NOT NULL,
                multiplier INTEGER NOT NULL,
                chance REAL NOT NULL,
                outcome TEXT NOT NULL,
                old_rank TEXT NOT NULL,
                new_rank TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()


init_db()


def save_history(user_id, target, multiplier, chance, outcome, old_rank, new_rank):
    with db() as conn:
        conn.execute(
            """INSERT INTO spin_history
               (user_id,target,multiplier,chance,outcome,old_rank,new_rank,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                str(user_id), target, int(multiplier), float(chance), outcome,
                old_rank, new_rank, datetime.now(timezone.utc).isoformat(timespec="seconds")
            ),
        )
        conn.commit()


def load_history(user_id, limit=30):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM spin_history WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (str(user_id), int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def daily_spin_count(user_id):
    # Daily limit resets at 00:00 UTC.
    today = datetime.now(timezone.utc).date().isoformat()
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM spin_history WHERE user_id=? AND created_at LIKE ?",
            (str(user_id), today + "%"),
        ).fetchone()
    return int(row["total"])


# ---------------- Flask website ----------------

app = Flask(__name__)
app.secret_key = FLASK_SECRET
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=BASE_URL.startswith("https://"),
    PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
)

PAGE = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GALAXY | Role Upgrader</title>
<style>
:root{--bg:#08070d;--panel:#12101a;--panel2:#191526;--line:#30263d;--purple:#a855f7;--gold:#e8c16b;--muted:#a69caf;--white:#f5f1fa}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--white);font:15px Inter,system-ui,Segoe UI,sans-serif}
header{height:72px;display:flex;align-items:center;justify-content:space-between;padding:0 25px;border-bottom:1px solid #211a2a;background:#0c0a11}
.brand{font-weight:950;letter-spacing:3px;font-size:20px}.brand b{color:var(--gold)}.profile{display:flex;gap:10px;align-items:center;background:var(--panel2);padding:9px 14px;border-radius:12px;color:#d5ccdf;font-size:13px}
.shell{display:grid;grid-template-columns:235px 1fr;min-height:calc(100vh - 72px)}
aside{padding:22px 15px;border-right:1px solid #211a2a;background:#0c0a11}.sidebrand{font-weight:900;letter-spacing:1px;margin:4px 8px 26px}.nav{display:block;width:100%;text-align:left;padding:13px 14px;border-radius:11px;color:#b9b1c4;margin:7px 0;background:transparent;border:0;font:inherit;cursor:pointer}.nav:hover{background:#1b1425;color:white}.nav.active{background:linear-gradient(100deg,#4b2277,#28163b);color:white}.nav span{margin-right:10px}
main{padding:25px 30px;min-width:0}.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:22px}.top h1{font-size:30px;margin:0;font-style:italic;font-weight:900}.actions{display:flex;gap:9px;align-items:center;flex-wrap:wrap}.pill{background:#211a2b;color:#d9d0e2;border-radius:10px;padding:11px 15px;font-weight:750;border:1px solid #382a48}.pill.gold{background:linear-gradient(100deg,#b98537,#edc46e);color:#17100a;border:0}
.grid{display:grid;grid-template-columns:minmax(220px,1fr) minmax(300px,1.28fr) minmax(220px,1fr);gap:20px;align-items:start}
.panel{min-height:260px;border:1px solid #302a37;border-radius:22px;background:#100e15;padding:20px;display:flex;flex-direction:column}.panel h2{font-size:17px;color:#c8bfce;margin:0}.empty{margin:auto;text-align:center;color:#aaa1b1;line-height:1.5;font-weight:650}.picked{margin:auto;text-align:center}.picked .symbol{font-size:42px;color:var(--gold)}.picked strong{display:block;margin-top:8px}.picked small{color:var(--muted)}
.middle{display:flex;flex-direction:column;align-items:center}.wheelarea{width:min(410px,100%);aspect-ratio:1;position:relative;display:grid;place-items:center;margin:5px auto 14px}.ticks{position:absolute;inset:0;border-radius:50%;background:repeating-conic-gradient(from 0deg,#5c5363 0deg 1deg,transparent 1deg 8deg);mask:radial-gradient(circle,transparent 0 68%,#000 69% 72%,transparent 73%)}.ring{position:absolute;inset:7%;border-radius:50%;background:#08070d;border:13px solid #17131d;box-shadow:0 0 0 2px #4a3b56,0 0 30px #8f43cf55;transition:transform 4s cubic-bezier(.12,.75,.12,1)}
.ring:after{content:"";position:absolute;inset:12%;border-radius:50%;border:2px solid #30283a;background:radial-gradient(circle,#0c0a10,#08070b 70%)}
.pointer{position:absolute;inset:0;z-index:3;width:auto;height:auto;border:0;transform-origin:50% 50%;transition:transform 6.5s cubic-bezier(.08,.78,.08,1);filter:none;pointer-events:none}.pointer:after{content:"";position:absolute;top:0;left:50%;transform:translateX(-50%);width:0;height:0;border-left:13px solid transparent;border-right:13px solid transparent;border-top:52px solid #fff;filter:drop-shadow(0 2px 5px #000)}
.center{z-index:4;position:relative;text-align:center}.chance{font-size:clamp(38px,5vw,58px);font-weight:950;letter-spacing:-2px}.chance small{font-size:22px}.caption{color:#b4abbc;font-weight:650;margin-top:2px}
.multis{display:grid;grid-template-columns:repeat(4,1fr);gap:9px;width:100%;max-width:465px}.multi{background:#14111a;border:1px solid #2c2435;color:#aaa1b2;border-radius:12px;padding:13px 5px;text-align:center;font-weight:850;cursor:pointer}.multi.active{background:#2b1b3d;border-color:#9252c4;color:#f1d5ff}.upgrade{width:100%;max-width:465px;margin-top:12px;padding:16px;border:0;border-radius:13px;background:linear-gradient(100deg,#6c3691,#382347);color:#fff;font-size:18px;font-weight:900;cursor:pointer}.upgrade:disabled{opacity:.5;cursor:not-allowed}.result{min-height:24px;margin-top:10px;text-align:center;color:var(--gold);font-weight:750;font-size:13px;white-space:pre-line}
.targetlist{margin-top:22px;display:grid;grid-template-columns:repeat(5,minmax(115px,1fr));gap:12px}.role{background:linear-gradient(160deg,#1b1622,#100e14);border:1px solid #352b3e;border-radius:16px;padding:16px 10px;text-align:center;cursor:pointer;min-height:115px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:7px}.role:hover,.role.selected{border-color:#a855f7;box-shadow:0 0 18px #9b4ddc55}.role.disabled{opacity:.35;cursor:not-allowed}.role .icon{font-size:28px}.role strong{font-size:12px}.role small{font-size:10px;color:#a59bad}
.note{color:#837b8c;font-size:11px;margin-top:16px;text-align:center;line-height:1.5}.access-status{display:inline-flex;align-items:center;gap:8px;border:1px solid #3a2b4a;background:#171020;color:#cdb9df;padding:9px 13px;border-radius:999px;font-size:12px;font-weight:800}.dot{width:8px;height:8px;border-radius:50%;background:#e8c16b;box-shadow:0 0 10px #e8c16b88}
.client-lock{margin:0 0 20px;padding:22px;border:1px solid #8b3caa;border-radius:18px;background:radial-gradient(circle at 90% 0%,#48205d88,transparent 45%),linear-gradient(135deg,#1c1026,#100d17);display:flex;align-items:center;gap:18px}.lock-icon{flex:0 0 54px;width:54px;height:54px;border-radius:16px;display:grid;place-items:center;background:#351b46;color:#f0c76e;font-size:26px;border:1px solid #70428a}.client-lock h2{margin:0 0 6px;font-size:18px;color:#f4d7ff}.client-lock p{margin:0;color:#c0b2ca;line-height:1.5;font-size:13px}.tag{display:inline-block;margin-top:10px;color:#f0c76e;background:#382719;border:1px solid #79582d;border-radius:7px;padding:5px 8px;font-size:10px;font-weight:900;letter-spacing:1px}
.secondary{display:none}.secondary h1{font-size:30px;font-style:italic}.muted{color:var(--muted)}.historyrow{padding:14px;border-bottom:1px solid var(--line);line-height:1.6}.historyrow:last-child{border-bottom:0}.logout{color:#d8c4e9;text-decoration:none;border:1px solid #3b2b4b;border-radius:9px;padding:9px 12px;font-weight:700}.login{display:inline-block;background:linear-gradient(100deg,#6c3691,#a855f7);color:white;text-decoration:none;padding:14px 20px;border-radius:12px;font-weight:900;margin-top:18px}
@media(max-width:1050px){.grid{grid-template-columns:1fr 1.2fr}.target{grid-column:1/-1}.targetlist{grid-template-columns:repeat(3,1fr)}}@media(max-width:700px){.shell{grid-template-columns:1fr}aside{display:flex;gap:5px;overflow:auto;padding:9px}.sidebrand{display:none}.nav{white-space:nowrap;width:auto;margin:0;padding:10px}.nav span{margin-right:5px}main{padding:18px 14px}.grid{grid-template-columns:1fr}.panel{min-height:170px}.middle{grid-row:1}.targetlist{grid-template-columns:repeat(2,1fr)}.top{align-items:flex-start;gap:10px;flex-direction:column}.wheelarea{width:min(330px,90vw)}header{padding:0 15px}.profile{font-size:11px}}

.daily-meter{background:linear-gradient(120deg,#171021,#211438);border:1px solid #493064;border-radius:16px;padding:17px 20px;margin:0 0 18px;box-shadow:0 10px 35px #0005}
.daily-meter>div:first-child{display:flex;align-items:center;justify-content:space-between;gap:12px}
.daily-label{font-size:11px;letter-spacing:2px;font-weight:900;color:#c7a5f5}
.daily-meter strong{font-size:22px;color:#fff}.daily-meter strong small{font-size:11px;letter-spacing:1px;color:#b9a8ce}
.daily-track{height:9px;background:#0b0811;border-radius:99px;overflow:hidden;margin-top:12px;border:1px solid #38264b}
.daily-track span{display:block;height:100%;background:linear-gradient(90deg,#8b42e8,#d7a4ff);border-radius:99px;box-shadow:0 0 12px #a855f7}
.daily-meter p{margin:9px 0 0;color:#a99ab8;font-size:12px}

.current-panel{gap:14px}.inventory-under{border-top:1px solid #30263d;padding-top:14px;margin-top:2px}.inventory-heading{font-size:11px;letter-spacing:2px;font-weight:900;color:#c7a5f5;margin-bottom:9px}.inventory-item{display:flex;align-items:center;gap:8px;padding:7px 9px;margin:5px 0;background:#191421;border:1px solid #30263d;border-radius:9px;font-size:12px}.inventory-item strong{font-size:11px}.inventory-item small{margin-left:auto;color:#e8c16b;font-size:9px;letter-spacing:1px}.stake-option:hover,.stake-option.selected{border-color:#a855f7;background:#261735;box-shadow:0 0 12px #a855f744}.stake-option:focus-visible{outline:2px solid #c78cff;outline-offset:2px}.choose-heading{margin:22px 0 -10px;color:#c7a5f5;font-size:12px;letter-spacing:2px}.ring{transition:none}.result{min-height:30px;font-size:15px}.result.win{color:#c78cff;text-shadow:0 0 14px #a855f788}.result.loss{color:#e8e3ec}
</style>
</head>
<body>
<header><div class="brand">✦ GALAXY<b>.</b></div><div class="profile">✦ &nbsp; {{ user.username if user else "Welcome to Galaxy" }} &nbsp; · &nbsp; {% if user %}Connected{% else %}Sign in{% endif %}</div></header>
<div class="shell">
<aside>
<div class="sidebrand">GALAXY ROLE UPGRADER</div>
<button class="nav active" data-page="upgrader"><span>⬆</span> Upgrader</button>
<button class="nav" data-page="collection"><span>▣</span> Role collection</button>
<button class="nav" data-page="inventory"><span>▦</span> Inventory</button>
<button class="nav" data-page="history"><span>◷</span> History</button>
</aside>
<main>
<div class="top"><h1 id="pageTitle">Upgrader</h1><div class="actions">
<div class="access-status"><span class="dot"></span><span>{{ "Galaxy access verified" if user else "Discord login required" }}</span></div>
<div class="pill gold">GALAXY</div><div class="pill">Live Discord roles</div>
{% if user %}<a class="logout" href="/logout">Logout</a>{% endif %}
</div></div>

{% if not user %}
<section class="panel" style="height:auto;min-height:250px;align-items:center;justify-content:center;text-align:center">
<h2 style="font-size:24px;color:#f5f1fa">Welcome to Galaxy Gamble</h2>
<p class="muted">Sign in with Discord to load your Galaxy rank and use the upgrader.</p>
<a class="login" href="/login">✦ LOGIN WITH DISCORD</a>
</section>
{% else %}
{% if blocked %}
<section class="client-lock"><div class="lock-icon">🔒</div><div><h2>Upgrader access restricted</h2><p>{{ blocked }}</p><span class="tag">ROLLING DISABLED</span></div></section>
{% endif %}
<section class="daily-meter">
<div><span class="daily-label">DAILY ROLLS</span><strong>{{ rolls_left }} <small>/ 10 LEFT</small></strong></div>
<div class="daily-track"><span style="width:{{ (rolls_used / 10 * 100)|round(0) }}%"></span></div>
<p>{{ rolls_used }} of 10 rolls used today · Resets at 00:00 UTC</p>
</section>
<section id="upgraderContent" {% if blocked %}style="opacity:.35;pointer-events:none"{% endif %}>
<div class="grid">
<section class="panel current-panel"><h2>Current role</h2><div class="picked"><div class="symbol" style="color:{{ current.color }}">{{ current.icon }}</div><strong>{{ current.name|upper }}</strong><small>{% if current_index is not none %}Your highest Galaxy rank{% else %}You have no Galaxy rank{% endif %}</small></div><div class="inventory-under"><div class="inventory-heading">▦ INVENTORY</div>{% if inventory %}{% for item in inventory %}<button type="button" class="inventory-item stake-option" data-name="{{ item.name }}" data-index="{{ item.index }}" style="width:100%;text-align:left;cursor:pointer;color:inherit"><span style="color:{{ item.color }}">{{ item.icon }}</span><strong>{{ item.name }}</strong>{% if item.is_highest %}<small>ACTIVE</small>{% endif %}</button>{% endfor %}<div class="muted" style="font-size:10px;margin-top:7px">Click a role to choose what you put at stake.</div>{% else %}<div class="muted" style="font-size:12px">No Galaxy roles found.</div>{% endif %}</div></section>
<section class="middle">
<div class="wheelarea"><div class="ticks"></div><div class="pointer"></div><div class="ring" id="ring"></div><div class="center"><div class="chance" id="chance">0.00<small>%</small></div><div class="caption">chance</div></div></div>
<div class="multis">
<button class="multi active" type="button" data-m="2">2x<br><small>Easy</small></button>
<button class="multi" type="button" data-m="3">3x<br><small>Normal</small></button>
<button class="multi" type="button" data-m="5">5x<br><small>Hard</small></button>
<button class="multi" type="button" data-m="10">10x<br><small>Expert</small></button>
</div>
<form action="/spin" method="POST" id="spinForm">
<input type="hidden" name="csrf" value="{{ csrf }}">
<input type="hidden" name="stake" id="stakeInput">
<input type="hidden" name="target" id="targetInput">
<input type="hidden" name="multiplier" id="multiplierInput" value="2">
<button class="upgrade" id="upgrade" type="submit" disabled>Choose a role to stake</button>
</form>
<div class="result" id="result">{{ result or "Choose a role in your Inventory to stake, then choose any role you don't own." }}</div>
</section>
<section class="panel target"><h2>Role you want to gamble for</h2><div class="picked" id="targetEmpty"><div class="symbol">✧</div><strong>Pick a target below</strong></div><div class="picked" id="targetPicked" style="display:none"><div class="symbol" id="targetIcon">✦</div><strong id="targetName"></strong><small>Selected target role</small></div></section>
</div>
<h2 class="choose-heading">CHOOSE A ROLE TO WIN</h2><div class="targetlist" id="targetlist">
{% for rank in available %}
<div class="role" data-name="{{ rank.name }}" data-index="{{ loop.index0 }}" data-chance="{{ rank.chance }}" data-color="{{ rank.color }}" data-icon="{{ rank.icon }}">
<div class="icon" style="color:{{ rank.color }}">{{ rank.icon }}</div><strong>{{ rank.name|upper }}</strong><small>Base chance {{ rank.chance }}%</small>
</div>
{% endfor %}
{% if not available %}<div class="panel" style="grid-column:1/-1;min-height:110px"><div class="empty">No target roles are available.</div></div>{% endif %}
</div>
<div class="note">Choose an owned role in Inventory to stake. A win swaps only that role for your selected target role; a loss demotes a staked rank by one, or removes a staked perk role. Your other roles stay untouched.</div>
</section>
{% endif %}

<section id="secondaryView" class="secondary"></section>
</main></div>
<script>
const currentRank = {{ current_index if current_index is not none else -1 }};
const isBlocked = {{ "true" if blocked else "false" }};
const pageSections = document.getElementById("upgraderContent");
const targetCards = [...document.querySelectorAll("#targetlist .role[data-name]")];
const stakeOptions = [...document.querySelectorAll(".stake-option")];
targetCards.forEach(card => { card.style.display = "none"; });
let selected = null, selectedStake = null, multiplier = 2, rotation = 0, busy = false;
const historyRows = {{ history|tojson }};
const allRoles = {{ all_roles|tojson }};
const serverChances = {{ chances|tojson }};
const ladderSize = {{ ladder_size }};
const winnable = {{ winnable|tojson }};
const ownedRoles = stakeOptions.map(x => x.dataset.name);

function drawWheel(value) {
  const ring = document.getElementById("ring");
  if (!ring) return;
  document.getElementById("chance").innerHTML = value.toFixed(2) + '<small>%</small>';
  const blackEnd = 360 - value * 3.6;
  // 0deg is 12 o'clock for both this gradient and the pointer. Purple = WIN.
  ring.style.background =
    `conic-gradient(from 0deg,#08070d 0deg ${blackEnd}deg,#a855f7 ${blackEnd}deg 360deg)`;
}
function updateChance() {
  drawWheel(selected ? serverChances[selected][multiplier] : 0);
}
// Where the pointer stops: inside the section matching the server's result,
// kept slightly away from the edges so the colour is never ambiguous.
function landingAngle(outcome, chance, roll) {
  const won = outcome === "WIN";
  const size = (won ? chance : 100 - chance) * 3.6;
  const start = won ? 360 - chance * 3.6 : 0;
  const offset = (won ? roll : roll - chance) * 3.6;
  const margin = Math.min(2, size * 0.25);
  return start + Math.min(size - margin, Math.max(margin, offset));
}
function chooseStake(option) {
  if (isBlocked || busy) return;
  selectedStake = option.dataset.name;
  stakeOptions.forEach(x => x.classList.toggle("selected", x === option));
  document.getElementById("stakeInput").value = selectedStake;
  selected = null;
  document.getElementById("targetInput").value = "";
  document.getElementById("targetEmpty").style.display = "block";
  document.getElementById("targetPicked").style.display = "none";
  let anyAvailable = false;
  targetCards.forEach(card => {
    // The rank one below the stake is what a loss already gives, so it can't be a target.
    const available = winnable.includes(card.dataset.name) && card.dataset.name !== selectedStake && !ownedRoles.includes(card.dataset.name)
      && !(Number(card.dataset.index) === Number(option.dataset.index) + 1
           && Number(card.dataset.index) < ladderSize);
    anyAvailable = anyAvailable || available;
    card.style.display = available ? "flex" : "none";
    card.classList.remove("selected");
    card.setAttribute("aria-disabled", available ? "false" : "true");
  });
  document.getElementById("upgrade").disabled = true;
  document.getElementById("upgrade").textContent = "Choose a target";
  document.getElementById("result").className = "result";
  document.getElementById("result").textContent = anyAvailable
    ? `Staking ${selectedStake}. Now choose a role to win.`
    : "There is no target available for this stake. Try another role.";
  updateChance();
}
function choose(card) {
  if (isBlocked || busy || !selectedStake || card.style.display === "none") return;
  selected = card.dataset.name;
  targetCards.forEach(x => x.classList.toggle("selected", x === card));
  document.getElementById("targetEmpty").style.display = "none";
  document.getElementById("targetPicked").style.display = "block";
  document.getElementById("targetName").textContent = selected;
  document.getElementById("targetIcon").textContent = card.dataset.icon;
  document.getElementById("targetIcon").style.color = card.dataset.color;
  document.getElementById("targetInput").value = selected;
  document.getElementById("upgrade").disabled = false;
  document.getElementById("upgrade").textContent = "🎰 UPGRADE";
  document.getElementById("result").textContent = `Staking ${selectedStake} for ${selected}.`;
  updateChance();
}
stakeOptions.forEach(option => option.addEventListener("click", () => chooseStake(option)));
targetCards.forEach(card => card.addEventListener("click", () => choose(card)));
document.querySelectorAll(".multi").forEach(button => button.addEventListener("click", () => {
  if (busy) return;  // never redraw the wheel during a spin
  multiplier = Number(button.dataset.m);
  document.getElementById("multiplierInput").value = String(multiplier);
  document.querySelectorAll(".multi").forEach(x => x.classList.toggle("active", x === button));
  updateChance();
}));
const form = document.getElementById("spinForm");
if (form) form.addEventListener("submit", async event => {
  event.preventDefault();
  if (!selected || !selectedStake || busy || isBlocked) return;
  busy = true;
  const button = document.getElementById("upgrade");
  const resultBox = document.getElementById("result");
  const pointer = document.querySelector(".pointer");
  button.disabled = true;
  button.textContent = "SPINNING...";
  resultBox.className = "result";
  resultBox.textContent = "";

  try {
    // Ask the server for the real result first. The pointer then spins to
    // the matching sector; the colored wheel stays completely still.
    const response = await fetch("/spin", {
      method: "POST",
      body: new FormData(form),
      headers: {"X-Requested-With": "XMLHttpRequest"}
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      resultBox.textContent = data.message || "The spin could not be completed. Please refresh and try again.";
      button.textContent = "TRY AGAIN";
      button.disabled = false;
      busy = false;
      return;
    }

    const animationDone = new Promise(resolve => {
      let finished = false;
      const finish = () => {
        if (finished) return;
        finished = true;
        resolve();
      };
      pointer.addEventListener("transitionend", finish, {once:true});
      setTimeout(finish, 6800);
    });

    // Redraw with the exact percentage the server rolled against.
    drawWheel(data.chance);
    const targetAngle = landingAngle(data.outcome, data.chance, data.roll);
    const landing = (Math.floor(rotation / 360) + 7) * 360 + targetAngle;
    pointer.style.transform = `rotate(${landing}deg)`;
    rotation = landing;

    await animationDone;
    resultBox.className = "result " + (data.outcome === "WIN" ? "win" : "loss");
    resultBox.textContent = data.outcome === "WIN" ? "✦ YOU WON! ✦" : "✦ YOU LOST ✦";
    button.textContent = "RESULT CONFIRMED";
    setTimeout(() => window.location.reload(), 2200);
  } catch (error) {
    resultBox.textContent = "Connection error. Refresh to check your roles.";
    button.textContent = "REFRESH PAGE";
    button.disabled = false;
    busy = false;
  }
});
function showPage(page) {
  document.querySelectorAll(".nav[data-page]").forEach(b => b.classList.toggle("active", b.dataset.page === page));
  const title = document.getElementById("pageTitle");
  const secondary = document.getElementById("secondaryView");
  const isUpgrader = page === "upgrader";
  if (pageSections) pageSections.style.display = isUpgrader ? "" : "none";
  secondary.style.display = isUpgrader ? "none" : "block";
  title.textContent = ({upgrader:"Upgrader",collection:"Role collection",inventory:"Inventory",history:"History"})[page];
  if (page === "collection") {
    secondary.innerHTML = '<p class="muted">Galaxy ranks, highest to lowest, followed by perk roles.</p><div class="targetlist">' +
      allRoles.map(r => `<div class="role" style="cursor:default"><div class="icon" style="color:${r.color}">${r.icon}</div><strong>${r.name.toUpperCase()}</strong><small>Base chance ${r.chance}%</small></div>`).join("") + '</div>';
  } else if (page === "inventory") {
    secondary.innerHTML = '<h2>Roles currently on your Discord account</h2><div class="panel" style="height:auto;min-height:120px;margin-top:18px">' +
      {{ inventory|tojson }}.map(r => `<div class="historyrow"><strong style="color:${r.color}">${r.icon} ${r.name}</strong>${r.is_highest ? ' <span class="muted">· highest rank</span>' : ''}</div>`).join("") +
      '</div>';
  } else if (page === "history") {
    secondary.innerHTML = '<p class="muted">Your recent Galaxy Gamble spins.</p>' +
      (historyRows.length ? '<div class="panel" style="height:auto;margin-top:18px">' +
      historyRows.map(h => `<div class="historyrow"><strong>${h.outcome}</strong> · Target: ${h.target} · ${h.multiplier}x<br><span class="muted">${h.old_rank} → ${h.new_rank} · ${h.created_at}</span></div>`).join("") +
      '</div>' : '<div class="panel" style="height:auto;min-height:110px;margin-top:18px"><div class="empty">No spins yet. Your results will appear here.</div></div>');
  }
}
updateChance();
document.querySelectorAll(".nav[data-page]").forEach(b => b.addEventListener("click", () => showPage(b.dataset.page)));
</script>
</body>
</html>
"""


def rank_payload(rank):
    return {"name": rank["name"], "chance": rank["chance"], "icon": rank["icon"], "color": rank["color"]}


def make_page(user=None, member=None, current_index=None, blocked=None, result=None):
    if current_index is not None:
        current = RANKS[current_index]
    else:
        current = {"name": "No rank", "icon": "✧", "color": "#a69caf"}
    available = RANKS if current_index is not None and not blocked else []
    inventory = []
    if member is not None:
        for i, rank in enumerate(RANKS):
            role = member.guild.get_role(rank["id"])
            if role and role in member.roles:
                inventory.append({**rank_payload(rank), "index": i, "is_highest": i == current_index})
    return render_template_string(
        PAGE,
        user=user,
        current=current,
        current_index=current_index,
        available=available,
        blocked=blocked,
        result=result,
        csrf=session.setdefault("csrf", secrets.token_urlsafe(24)),
        history=load_history(user["id"]) if user else [],
        all_roles=[rank_payload(r) for r in RANKS],
        ladder_size=LADDER_SIZE,
        winnable=WINNABLE,
        inventory=inventory,
        chances={r["name"]: {m: win_chance(i, m) for m in MULTIPLIERS} for i, r in enumerate(RANKS)},
        rolls_used=daily_spin_count(user["id"]) if user else 0,
        rolls_left=max(0, 10 - daily_spin_count(user["id"])) if user else 10,
    )


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "DENY"
    return response


@app.route("/")
def home():
    user = session.get("user")
    if not user:
        return make_page()
    try:
        member = run_discord(fetch_member(int(user["id"])))
        allowed, index, reason = eligibility(member)
        return make_page(user=user, member=member, current_index=index, blocked=None if allowed else reason,
                         result=session.pop("result", None))
    except Exception as exc:
        print("Home membership check error:", repr(exc))
        return "Could not verify your Discord membership. Make sure the bot is online and in Galaxy.", 503


@app.route("/login")
def login():
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    }
    return redirect("https://discord.com/oauth2/authorize?" + urlencode(params))


@app.route("/callback")
def callback():
    code = request.args.get("code")
    state = request.args.get("state")
    if not code or not state:
        return "Discord authorization was cancelled or missing.", 400
    if not secrets.compare_digest(state, session.get("oauth_state", "")):
        return "Invalid login state. Please return and log in again.", 400
    session.pop("oauth_state", None)

    try:
        token_response = requests.post(
            "https://discord.com/api/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=20,
        )
        if token_response.status_code != 200:
            print("OAuth token error:", token_response.status_code, token_response.text[:500])
            return "Discord login failed. Check the OAuth redirect URL in the Developer Portal.", 502
        access_token = token_response.json()["access_token"]
        user_response = requests.get(
            DISCORD_API + "/users/@me",
            headers={"Authorization": "Bearer " + access_token},
            timeout=20,
        )
        if user_response.status_code != 200:
            return "Could not retrieve your Discord account.", 502
        user = user_response.json()
        member = run_discord(fetch_member(int(user["id"])))
        allowed, _, reason = eligibility(member)
        if not allowed:
            return "Galaxy Gamble access denied: " + reason, 403

        session.clear()
        session.permanent = True
        session["user"] = {"id": user["id"], "username": user.get("global_name") or user["username"]}
        session["csrf"] = secrets.token_urlsafe(24)
        return redirect("/")
    except Exception as exc:
        print("OAuth callback error:", repr(exc))
        return "Could not verify your Galaxy membership. Confirm that you are in the server and the bot is online.", 503


@app.route("/spin", methods=["POST"])
def spin():
    user = session.get("user")
    if not user:
        return redirect("/login")
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        abort(400, "Invalid form token. Refresh the page and try again.")

    user_id = int(user["id"])
    with spin_lock:
        if user_id in spin_locks:
            return "Your previous spin is still processing. Refresh in a moment.", 409
        spin_locks.add(user_id)

    try:
        used_today = daily_spin_count(user_id)
        if used_today >= 10:
            limit_message = "Daily limit reached! Your next 10 rolls unlock at 00:00 UTC."
            session["result"] = "⏳ " + limit_message
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify(message=limit_message), 429
            return redirect("/")

        member = run_discord(fetch_member(user_id))
        allowed, current, reason = eligibility(member)
        if not allowed:
            return "Gamble blocked: " + reason, 403

        target_name = request.form.get("target", "")
        target_index = RANK_BY_NAME.get(target_name)
        if target_index is None:
            return "Invalid rank selection.", 400

        try:
            multiplier = int(request.form.get("multiplier", "2"))
        except ValueError:
            return "Invalid multiplier.", 400
        if multiplier not in MULTIPLIERS:
            return "Invalid multiplier.", 400

        stake_name = request.form.get("stake", "")
        stake_index = RANK_BY_NAME.get(stake_name)
        if stake_index is None:
            msg = "Choose a role from your Inventory to stake."
            return (jsonify(message=msg), 400) if request.headers.get("X-Requested-With") == "XMLHttpRequest" else (msg, 400)
        stake_role = member.guild.get_role(RANKS[stake_index]["id"])
        if stake_role is None or stake_role not in member.roles:
            msg = "The staked role is no longer in your inventory. Refresh the page."
            return (jsonify(message=msg), 400) if request.headers.get("X-Requested-With") == "XMLHttpRequest" else (msg, 400)
        if target_name not in WINNABLE:
            msg = "That role can't be won."
            return (jsonify(message=msg), 400) if request.headers.get("X-Requested-With") == "XMLHttpRequest" else (msg, 400)
        if target_index == stake_index:
            msg = "Your target must be different from the role you stake."
            return (jsonify(message=msg), 400) if request.headers.get("X-Requested-With") == "XMLHttpRequest" else (msg, 400)
        if target_index == stake_index + 1 and target_index < LADDER_SIZE:
            msg = "You can't target the rank directly below your stake, because a loss gives you that rank anyway."
            return (jsonify(message=msg), 400) if request.headers.get("X-Requested-With") == "XMLHttpRequest" else (msg, 400)
        target_role = member.guild.get_role(RANKS[target_index]["id"])
        if target_role is None:
            msg = "The selected target role is missing from the server."
            return (jsonify(message=msg), 400) if request.headers.get("X-Requested-With") == "XMLHttpRequest" else (msg, 400)
        if target_role in member.roles:
            msg = "You already own that target role. Refresh the page."
            return (jsonify(message=msg), 400) if request.headers.get("X-Requested-With") == "XMLHttpRequest" else (msg, 400)

        target_rank = RANKS[target_index]
        chance = win_chance(target_index, multiplier)
        roll = random.random() * 100
        won = roll < chance
        old_name = stake_name
        outcome = "WIN" if won else "LOSS"
        granted = run_discord(resolve_stake(member, stake_index, target_index, won))
        if won:
            new_name = target_rank["name"]
            message = (
                f"🎉 YOU WON!\n{stake_name} was exchanged for {new_name}.\n"
                f"Win chance: {chance:.2f}% ({multiplier}x)"
            )
        else:
            if granted is not None:
                new_name = RANKS[granted]["name"]
                change = f"You were demoted from {stake_name} to {new_name}."
            else:
                new_name = "Staked role lost"
                change = f"You lost {stake_name}."
            message = (
                f"💔 YOU LOST!\n{change} Your other roles stayed untouched.\n"
                f"Win chance was {chance:.2f}% ({multiplier}x)"
            )

        save_history(
            user_id, target_rank["name"], multiplier, chance, outcome,
            old_name, new_name
        )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(outcome=outcome, message=message, new_rank=new_name, chance=chance, roll=roll)
        session["result"] = message
        return redirect("/")
    except Exception as exc:
        print("Spin processing error:", repr(exc))
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(message="Something went wrong while processing the spin. Please try again."), 500
        return "Something went wrong while processing the spin. Please check the bot logs.", 500
    finally:
        with spin_lock:
            spin_locks.discard(user_id)


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")


@app.route("/health")
def health():
    return "Galaxy Gamble is online!"


def start_website():
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        use_reloader=False,
        threaded=True,
    )


if __name__ == "__main__":
    threading.Thread(target=start_website, daemon=True).start()
    bot.run(TOKEN)
