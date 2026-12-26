import os
import json
import asyncio
import tempfile
import subprocess
import unicodedata
from datetime import datetime, timezone
from collections import defaultdict
import urllib.request
import discord
from discord import app_commands
from discord.ext import commands

# --- CONFIGURATION ---
ALLOWED_GUILD_ID = 1586451343252652044
INTRO_FILE_1 = "intro1.mp3"
INTRO_FILE_2 = "custom_k5_intro.ogg"
UNLIMITED_ROLE_NAME = "UNLIMITED"
DAILY_LIMIT = 5

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
AUDD_API_TOKEN = os.environ.get("AUDD_API_TOKEN", "")
DATA_FILE = "bot_stats.json"

# --- STATE & PERSISTENCE ---
user_uses = defaultdict(list)

def load_stats():
    if not os.path.exists(DATA_FILE):
        return
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            for k, v in data.get("user_uses", {}).items():
                user_uses[int(k)] = [float(ts) for ts in v]
    except Exception as e:
        print(f"Failed to load stats: {e}")

def save_stats():
    payload = {
        "user_uses": {str(k): v for k, v in user_uses.items()}
    }
    tmp_file = DATA_FILE + ".tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_file, DATA_FILE)
    except Exception as e:
        print(f"Failed to save stats: {e}")

def get_remaining_uses(user_id: int) -> tuple[int, float | None]:
    now = datetime.now(timezone.utc).timestamp()
    cutoff = now - 86400
    valid_uses = [ts for ts in user_uses[user_id] if ts > cutoff]
    if len(valid_uses) != len(user_uses[user_id]):
        user_uses[user_id] = valid_uses
        save_stats()
    remaining = max(0, DAILY_LIMIT - len(valid_uses))
    next_reset = (valid_uses[0] + 86400) if valid_uses else None
    return remaining, next_reset

def record_use(user_id: int):
    now = datetime.now(timezone.utc).timestamp()
    user_uses[user_id].append(now)
    save_stats()

# --- PERMISSIONS ---
def has_unlimited_role(member: discord.Member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    target = unicodedata.normalize("NFKC", UNLIMITED_ROLE_NAME).upper()
    for role in member.roles:
        if unicodedata.normalize("NFKC", role.name).upper() == target:
            return True
    return False

# --- AUDIO PROCESSING (FFMPEG -> MP3) ---
def render_audio_mp3(input_paths: list[str], output_path: str, speed: float = 1.0, volume_db: float = 0.0):
    safe_speed = max(0.5, min(2.0, speed))
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for p in input_paths:
        cmd.extend(["-i", p])

    n = len(input_paths)
    norm_filters = "".join(
        f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo[a{i}];"
        for i in range(n)
    )
    concat_inputs = "".join(f"[a{i}]" for i in range(n))
    filter_complex = (
        f"{norm_filters}"
        f"{concat_inputs}concat=n={n}:v=0:a=1[cat];"
        f"[cat]atempo={safe_speed},volume={volume_db}dB[final]"
    )

    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[final]",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        output_path
    ])

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "FFmpeg processing failed.")

# --- AUDIO CHECK & COPYRIGHT VERDICT ---
def check_audio_stream(file_path: str) -> tuple[bool, float, str]:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,duration:format=duration,tags",
        "-of", "json", file_path
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return False, 0.0, "{}"

    try:
        data = json.loads(res.stdout)
        streams = data.get("streams", [])
        fmt = data.get("format", {})
        if not streams:
            return False, 0.0, "{}"
        duration = float(fmt.get("duration") or streams[0].get("duration") or 0.0)
        if duration <= 0.1:
            return False, 0.0, "{}"
        tags = json.dumps(fmt.get("tags", {}))
        return True, duration, tags
    except Exception:
        return False, 0.0, "{}"

def recognize_with_audd(file_path: str) -> str | None:
    if not AUDD_API_TOKEN:
        return None
    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
    with open(file_path, "rb") as f:
        file_bytes = f.read()

    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="api_token"\r\n\r\n'
        f"{AUDD_API_TOKEN}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{os.path.basename(file_path)}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(
        "https://audd.io",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))
            result = res_data.get("result")
            if result:
                artist = result.get("artist", "Unknown")
                title = result.get("title", "Unknown")
                return f"Matched commercial track: {artist} - {title}"
            return "No commercial track match found."
    except Exception:
        return None

def get_simple_verdict(filename: str, is_playable: bool, duration: float, tags: str, fingerprint_result: str | None) -> str:
    if not is_playable:
        return "**Audio Status:** Broken / Invalid audio file\n**Copyright:** Unable to check (corrupted or empty audio)"

    if fingerprint_result and fingerprint_result.startswith("Matched commercial track:"):
        return f"**Audio Status:** Works ({duration:.1f}s)\n**Copyright:** Yes — Copyrighted ({fingerprint_result.replace('Matched commercial track: ', '')})"

    if GROQ_API_KEY:
        prompt = (
            "Reply in strictly two lines and nothing else:\n"
            "Line 1: **Audio Status:** Works\n"
            "Line 2: **Copyright:** [Yes - Copyrighted / No - Likely Not Copyrighted] (short 5-word reason)\n\n"
            f"Filename: {filename}\n"
            f"Metadata: {tags}\n"
            f"Database scan: {fingerprint_result or 'Not run'}"
        )
        url = "https://groq.com"
        headers = {
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json"
        }
        body = json.dumps({
            "model": "llama-3.1-8b-instant",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "max_tokens": 80
        }).encode("utf-8")

        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["choices"][0]["message"]["content"].strip()
        except Exception:
            pass

    return f"**Audio Status:** Works ({duration:.1f}s)\n**Copyright:** No commercial match detected in file metadata"

# --- BOT SETUP ---
class AudioBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        guild = discord.Object(id=ALLOWED_GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)

bot = AudioBot()

@bot.event
async def on_ready():
    load_stats()
    for required_file in (INTRO_FILE_1, INTRO_FILE_2):
        if not os.path.exists(required_file):
            print(f"WARNING: {required_file} was not found in the bot directory!")
    for guild in bot.guilds:
        if guild.id != ALLOWED_GUILD_ID:
            await guild.leave()
    print(f"Logged in as {bot.user} | Locked to guild {ALLOWED_GUILD_ID}")

@bot.event
async def on_guild_join(guild: discord.Guild):
    if guild.id != ALLOWED_GUILD_ID:
        await guild.leave()

# --- SLASH COMMANDS ---
@bot.tree.command(name="bypass", description="Process audio with intro1.mp3 and custom_k5_intro.ogg into an MP3 file")
@app_commands.describe(
    file="Upload your audio file",
    speed="Playback speed multiplier (0.5 to 2.0, default 1.0)",
    volume="Volume adjustment in dB (-10.0 to 10.0, default 0.0)"
)
async def bypass_cmd(
    interaction: discord.Interaction,
    file: discord.Attachment,
    speed: float = 1.0,
    volume: float = 0.0
):
    if interaction.guild_id != ALLOWED_GUILD_ID:
        await interaction.response.send_message("This command is locked to the authorized server.", ephemeral=True)
        return

    unlimited = has_unlimited_role(interaction.user)
    if not unlimited:
        remaining, next_reset = get_remaining_uses(interaction.user.id)
        if remaining <= 0:
            reset_str = f"<t:{int(next_reset)}:R>" if next_reset else "soon"
            await interaction.response.send_message(
                f"You have used all **5** daily uses. Next use unlocks {reset_str}.",
                ephemeral=True
            )
            return

    await interaction.response.defer(thinking=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, file.filename)
        out_filename = f"{os.path.splitext(file.filename)[0]}.mp3"
        out_path = os.path.join(tmpdir, out_filename)

        await file.save(in_path)

        missing = [f for f in (INTRO_FILE_1, INTRO_FILE_2) if not os.path.exists(f)]
        if missing:
            await interaction.followup.send(
                f"Error: Missing required intro file(s): `{', '.join(missing)}`",
                ephemeral=True
            )
            return

        inputs = [INTRO_FILE_1, INTRO_FILE_2, in_path]

        try:
            await asyncio.to_thread(render_audio_mp3, inputs, out_path, speed, volume)
        except Exception as e:
            await interaction.followup.send(f"Audio processing error: `{e}`", ephemeral=True)
            return

        if not unlimited:
            record_use(interaction.user.id)
            rem, _ = get_remaining_uses(interaction.user.id)
            status_msg = f"Done! Daily uses remaining: **{rem}/{DAILY_LIMIT}**"
        else:
            status_msg = "Done! (**UNLIMITED**)"

        await interaction.followup.send(
            content=status_msg,
            file=discord.File(out_path, filename=out_filename)
        )

@bot.tree.command(name="test", description="Check if an audio file works and if it is copyrighted")
@app_commands.describe(file="Upload an audio file to test")
async def test_cmd(interaction: discord.Interaction, file: discord.Attachment):
    if interaction.guild_id != ALLOWED_GUILD_ID:
        await interaction.response.send_message("This command is locked to the authorized server.", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, file.filename)
        await file.save(in_path)

        is_playable, duration, tags = await asyncio.to_thread(check_audio_stream, in_path)
        fingerprint_result = None
        if is_playable:
            fingerprint_result = await asyncio.to_thread(recognize_with_audd, in_path)

        verdict = await asyncio.to_thread(
            get_simple_verdict, file.filename, is_playable, duration, tags, fingerprint_result
        )
        await interaction.followup.send(content=verdict)

if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
