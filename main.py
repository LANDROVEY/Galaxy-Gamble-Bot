
import os
import random
import threading
import asyncio
import secrets
import time

import discord
from discord.ext import commands
from discord import app_commands

from flask import Flask, request, redirect, session, render_template_string
import requests

# ==========================================
# GALAXY GAMBLE CONFIG
# ==========================================

TOKEN = os.getenv("DISCORD_TOKEN")
CLIENT_ID = os.getenv("CLIENT_ID", "1587314818854158338")
CLIENT_SECRET = os.getenv("CLIENT_SECRET")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
CLIENT_ROLE_ID = int(os.getenv("CLIENT_ROLE_ID", "0"))

BASE_URL = os.getenv(
    "BASE_URL",
    "https://galaxy-gambles.onrender.com"
).rstrip("/")

REDIRECT_URI = BASE_URL + "/callback"

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing")

if not CLIENT_SECRET:
    raise RuntimeError("CLIENT_SECRET is missing")

if not GUILD_ID or not CLIENT_ROLE_ID:
    raise RuntimeError("GUILD_ID or CLIENT_ROLE_ID is missing")

# ==========================================
# GALAXY RANKS
# ==========================================

# Highest rank first, lowest rank last.

RANKS = [
    {
        "name": "Co Owner",
        "id": 1584190238866018334,
        "chance": 10
    },
    {
        "name": "Moderator",
        "id": 1584192496857260062,
        "chance": 15
    },
    {
        "name": "Head Admin",
        "id": 1584190621470429234,
        "chance": 20
    },
    {
        "name": "Head MM",
        "id": 1584192056983552081,
        "chance": 25
    },
    {
        "name": "Senior MM",
        "id": 1584192177263870083,
        "chance": 30
    },
    {
        "name": "Junior MM",
        "id": 1584192342519324732,
        "chance": 35
    },
    {
        "name": "Ticket Support",
        "id": 1584192611147710584,
        "chance": 40
    },
    {
        "name": "Vouched",
        "id": 1584192655967920138,
        "chance": 40
    },
    {
        "name": "Notifications",
        "id": 1584192704206872621,
        "chance": 40
    }
]

# ==========================================
# DISCORD BOT
# ==========================================

intents = discord.Intents.default()
intents.members = False

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

bot_loop = None
bot_ready = threading.Event()
spin_locks = set()
lock = threading.Lock()

def get_guild():
    return bot.get_guild(GUILD_ID)

async def fetch_member(user_id):
    guild = get_guild()

    if guild is None:
        raise RuntimeError("Bot cannot access the Galaxy server")

    return await guild.fetch_member(user_id)

def run_discord(coro):
    if not bot_ready.is_set():
        raise RuntimeError("Discord bot is not ready")

    future = asyncio.run_coroutine_threadsafe(
        coro,
        bot_loop
    )

    return future.result(timeout=30)

def get_member_rank(member):
    found = []

    for index, rank in enumerate(RANKS):
        role = member.guild.get_role(rank["id"])

        if role and role in member.roles:
            found.append(index)

    if len(found) != 1:
        return None

    return found[0]

async def change_rank(member, new_index):
    guild = member.guild

    rank_roles = []

    for rank in RANKS:
        role = guild.get_role(rank["id"])

        if role:
            rank_roles.append(role)

    target = guild.get_role(
        RANKS[new_index]["id"]
    )

    if target is None:
        raise RuntimeError("Target rank role does not exist")

    await member.remove_roles(
        *[r for r in rank_roles if r in member.roles],
        reason="Galaxy Gamble rank update"
    )

    await member.add_roles(
        target,
        reason="Galaxy Gamble rank update"
    )

# ==========================================
# PRIVATE /GAMBLE COMMAND
# ==========================================

@bot.tree.command(
    name="gamble",
    description="Open the Galaxy Gamble website"
)
async def gamble(interaction: discord.Interaction):

    await interaction.response.defer(ephemeral=True)

    if interaction.guild_id != GUILD_ID:
        await interaction.followup.send(
            "❌ This command only works in Galaxy.",
            ephemeral=True
        )
        return

    try:
        member = await fetch_member(interaction.user.id)

        if any(r.id == CLIENT_ROLE_ID for r in member.roles):
            await interaction.followup.send(
                "❌ Clients cannot gamble!",
                ephemeral=True
            )
            return

        current_rank = get_member_rank(member)

        if current_rank is None:
            await interaction.followup.send(
                "❌ You need exactly one Galaxy rank to gamble.",
                ephemeral=True
            )
            return

        view = discord.ui.View(timeout=300)

        view.add_item(
            discord.ui.Button(
                label="OPEN GALAXY GAMBLE",
                url=BASE_URL,
                style=discord.ButtonStyle.link,
                emoji="🎰"
            )
        )

        await interaction.followup.send(
            "🌌 **GALAXY GAMBLE**\n"
            "Your rank has been verified!\n\n"
            "Open the website and sign in with Discord "
            "to start playing.",
            view=view,
            ephemeral=True
        )

    except Exception:
        await interaction.followup.send(
            "❌ Could not verify your Galaxy account. "
            "Please try again.",
            ephemeral=True
        )

# ==========================================
# BOT STARTUP
# ==========================================

@bot.event
async def on_ready():
    global bot_loop

    bot_loop = asyncio.get_running_loop()

    try:
        guild = discord.Object(id=GUILD_ID)
        bot.tree.copy_global_to(guild=guild)

        synced = await bot.tree.sync(guild=guild)

        print(f"Synced {len(synced)} commands")
    except Exception as e:
        print("Command sync error:", e)

    bot_ready.set()

    print(f"Galaxy Gamble Bot online: {bot.user}")

# ==========================================
# FLASK WEBSITE
# ==========================================

app = Flask(__name__)

app.secret_key = os.getenv(
    "FLASK_SECRET",
    secrets.token_hex(32)
)

DISCORD_API = "https://discord.com/api/v10"

PAGE = """
<!DOCTYPE html>
<html>
<head>
<title>Galaxy Gambles</title>
<meta name="viewport" content="width=device-width, initial-scale=1">

<style>
* {
    box-sizing: border-box;
}

body {
    margin: 0;
    min-height: 100vh;
    background: radial-gradient(circle at top, #25105c, #080513 65%);
    color: white;
    font-family: Arial, sans-serif;
    text-align: center;
    padding: 35px 15px;
}

.container {
    max-width: 650px;
    margin: auto;
    background: rgba(25, 15, 55, 0.88);
    border: 1px solid #7545d8;
    border-radius: 22px;
    padding: 28px;
    box-shadow: 0 0 35px #5625a455;
}

h1 {
    font-size: 38px;
    color: #bb91ff;
    text-shadow: 0 0 18px #873dff;
}

.subtitle {
    color: #c8b7e8;
}

button, .login {
    background: linear-gradient(90deg, #7029df, #a044ff);
    color: white;
    border: none;
    padding: 14px 22px;
    border-radius: 12px;
    cursor: pointer;
    font-size: 15px;
    font-weight: bold;
    margin: 8px;
    text-decoration: none;
    display: inline-block;
}

button:hover, .login:hover {
    filter: brightness(1.2);
}

select {
    background: #170e30;
    color: white;
    border: 1px solid #9859ff;
    padding: 13px;
    border-radius: 10px;
    width: 100%;
    margin: 15px 0;
    font-size: 16px;
}

.wheel {
    width: 210px;
    height: 210px;
    border-radius: 50%;
    margin: 25px auto;
    background: conic-gradient(
        #873cff,
        #25105c,
        #a75cff,
        #25105c,
        #873cff
    );
    border: 8px solid #d0a9ff;
    box-shadow: 0 0 30px #8b42ff;
    display: flex;
    justify-content: center;
    align-items: center;
    font-size: 55px;
}

.result {
    background: #160d2b;
    border-radius: 12px;
    padding: 18px;
    margin-top: 20px;
    white-space: pre-line;
}

.rank {
    color: #d1a9ff;
    font-weight: bold;
}

.small {
    color: #a99ac5;
    font-size: 12px;
}

</style>
</head>

<body>
<div class="container">

<h1>🌌 GALAXY GAMBLE</h1>

<p class="subtitle">
Risk your rank. Climb the Galaxy ladder.
</p>

{% if not user %}

<h2>Welcome to Galaxy</h2>
<p>Sign in with Discord to continue.</p>

<a class="login" href="/login">
Login with Discord
</a>

{% else %}

<h2>Welcome, {{ user.username }}</h2>

<p>Your current rank:</p>

<h2 class="rank">{{ current_rank }}</h2>

<div class="wheel" id="wheel">🌌</div>

<form action="/spin" method="POST">

<label>Select your promotion target:</label>

<select name="target" required>
{% for rank in available %}
<option value="{{ rank.name }}">
{{ rank.name }} — {{ rank.chance }}% chance
</option>
{% endfor %}
</select>

<button type="submit" id="spin">
🎰 SPIN THE WHEEL
</button>

</form>

{% if result %}
<div class="result">{{ result }}</div>
{% endif %}

<a href="/logout" class="login">Logout</a>

{% endif %}

<p class="small">
GALAXY GAMBLE • VIRTUAL RANKS ONLY
</p>

</div>

<script>
const form = document.querySelector("form");

if (form) {
    form.addEventListener("submit", function() {
        const wheel = document.getElementById("wheel");
        const button = document.getElementById("spin");

        button.disabled = true;
        button.innerText = "SPINNING...";

        wheel.style.transition = "transform 2s ease";
        wheel.style.transform = "rotate(1440deg)";
    });
}
</script>

</body>
</html>
"""

# ==========================================
# DISCORD OAUTH
# ==========================================

@app.route("/")
def home():
    user = session.get("user")

    if not user:
        return render_template_string(
            PAGE,
            user=None,
            current_rank=None,
            available=[],
            result=None
        )

    try:
        member = run_discord(
            fetch_member(int(user["id"]))
        )

        if any(r.id == CLIENT_ROLE_ID for r in member.roles):
            session.clear()
            return "Clients cannot gamble."

        index = get_member_rank(member)

        if index is None:
            session.clear()
            return "You need exactly one Galaxy rank."

        available = RANKS[:index]

        return render_template_string(
            PAGE,
            user=user,
            current_rank=RANKS[index]["name"],
            available=available,
            result=session.pop("result", None)
        )

    except Exception:
        return "Could not verify your Discord membership."

@app.route("/login")
def login():
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state

    url = (
        "https://discord.com/oauth2/authorize"
        f"?client_id={CLIENT_ID}"
        f"&redirect_uri={requests.utils.quote(REDIRECT_URI, safe='')}"
        "&response_type=code"
        "&scope=identify"
        f"&state={state}"
    )

    return redirect(url)

@app.route("/callback")
def callback():
    code = request.args.get("code")
    state = request.args.get("state")

    if not code or not state:
        return "Missing Discord authorization."

    if state != session.get("oauth_state"):
        return "Invalid login state."

    session.pop("oauth_state", None)

    token_response = requests.post(
        "https://discord.com/api/oauth2/token",
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI
        },
        headers={
            "Content-Type": "application/x-www-form-urlencoded"
        },
        timeout=15
    )

    if token_response.status_code != 200:
        return "Discord login failed."

    access_token = token_response.json()["access_token"]

    user_response = requests.get(
        DISCORD_API + "/users/@me",
        headers={
            "Authorization": "Bearer " + access_token
        },
        timeout=15
    )

    if user_response.status_code != 200:
        return "Could not retrieve Discord account."

    user = user_response.json()

    try:
        member = run_discord(
            fetch_member(int(user["id"]))
        )

        if any(r.id == CLIENT_ROLE_ID for r in member.roles):
            return "Clients cannot gamble."

        if get_member_rank(member) is None:
            return "You need exactly one Galaxy rank."

    except Exception:
        return "You must be a member of Galaxy."

    session.clear()
    session["user"] = {
        "id": user["id"],
        "username": user["username"]
    }

    return redirect("/")

# ==========================================
# GAMBLING SYSTEM
# ==========================================

@app.route("/spin", methods=["POST"])
def spin():

    user = session.get("user")

    if not user:
        return redirect("/login")

    user_id = int(user["id"])

    with lock:
        if user_id in spin_locks:
            return "Your previous spin is still processing."

        spin_locks.add(user_id)

    try:
        member = run_discord(
            fetch_member(user_id)
        )

        if any(r.id == CLIENT_ROLE_ID for r in member.roles):
            session.clear()
            return "Clients cannot gamble."

        current = get_member_rank(member)

        if current is None:
            return "You need exactly one Galaxy rank."

        target_name = request.form.get("target")

        target = next(
            (
                (i, rank)
                for i, rank in enumerate(RANKS)
                if rank["name"] == target_name
            ),
            None
        )

        if target is None:
            return "Invalid rank selection."

        target_index, target_rank = target

        # Only allow promotion targets.
        if target_index >= current:
            return "Invalid promotion target."

        # Roll the selected rank's probability.
        won = random.random() * 100 < target_rank["chance"]

        if won:
            new_index = target_index

            message = (
                "🎉 YOU WON!\n\n"
                f"You received: {target_rank['name']}\n"
                f"Win chance: {target_rank['chance']}%"
            )

        else:
            new_index = min(current + 1, len(RANKS) - 1)

            message = (
                "💔 YOU LOST!\n\n"
                f"You dropped to: {RANKS[new_index]['name']}\n"
                "Better luck next time!"
            )

        run_discord(
            change_rank(member, new_index)
        )

        session["result"] = message

        return redirect("/")

    except Exception as e:
        print("Gamble error:", repr(e))
        return "Something went wrong. No result was recorded."

    finally:
        with lock:
            spin_locks.discard(user_id)

# ==========================================
# LOGOUT
# ==========================================

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")

# ==========================================
# RENDER KEEP-ALIVE
# ==========================================

@app.route("/health")
def health():
    return "Galaxy Gamble is online!"

def start_website():
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        use_reloader=False
    )

# ==========================================
# START EVERYTHING
# ==========================================

if __name__ == "__main__":

    threading.Thread(
        target=start_website,
        daemon=True
    ).start()

    bot.run(TOKEN)
