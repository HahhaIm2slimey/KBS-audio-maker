import os
import json
import asyncio
import tempfile
import subprocess
import unicodedata
from datetime import datetime, timezone
from collections import defaultdict
import discord
from discord import app_commands
from discord.ext import commands
from shazamio import Shazam

# --- CONFIGURATION ---
ALLOWED_GUILD_ID = 1586451343252652044
INTRO_FILE_1 = "intro1.mp3"
INTRO_FILE_2 = "custom_k5_intro.ogg"  # Server intro (skipped for UNLIMITED role)
UNLIMITED_ROLE_NAME = "UNLIMITED"
DAILY_LIMIT = 5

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

# --- AUDIO CHECK & SHAZAM COPYRIGHT VERDICT ---
def check_audio_stream(file_path: str) -> tuple[bool, float]:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,duration:format=duration",
        "-of", "json", file_path
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return False, 0.0

    try:
        data = json.loads(res.stdout)
        streams = data.get("streams", [])
        fmt = data.get("format", {})
        if not streams:
            return False, 0.0
        duration = float(fmt.get("duration") or streams[0].get("duration") or 0.0)
        if duration <= 0.1:
            return False, 0.0
        return True, duration
    except Exception:
        return False, 0.0

async def recognize_with_shazam(file_path: str) -> str | None:
    try:
        async with Shazam() as shazam:
            out = await shazam.recognize(file_path)
            if isinstance(out, dict):
                track = out.get("track")
                if track:
                    title = track.get("title", "Unknown")
                    artist = track.get("subtitle", "Unknown")
                    return f"Matched commercial track: {artist} - {title}"
                return "No commercial track match found."
            track = getattr(out, "track", None)
            if track:
                title = getattr(track, "title", "Unknown")
                artist = getattr(track, "subtitle", "Unknown")
                return f"Matched commercial track: {artist} - {title}"
            return "No commercial track match found."
    except Exception:
        return None

def get_simple_verdict(is_playable: bool, duration: float, fingerprint_result: str | None) -> str:
    if not is_playable:
        return "**Audio Status:** Broken / Invalid audio file\n**Copyright:** Unable to check (corrupted or empty audio)"

    if fingerprint_result and fingerprint_result.startswith("Matched commercial track:"):
        track_info = fingerprint_result.replace("Matched commercial track: ", "")
        return f"**Audio Status:** Works ({duration:.1f}s)\n**Copyright:** Yes — Copyrighted ({track_info})"

    if fingerprint_result == "No commercial track match found.":
        return f"**Audio Status:** Works ({duration:.1f}s)\n**Copyright:** No — No Shazam match found"

    return f"**Audio Status:** Works ({duration:.1f}s)\n**Copyright:** Unable to complete Shazam scan"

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
@bot.tree.command(name="bypass", description="Process audio with intros into an MP3 file")
@app_commands.describe(
    file="Upload your audio file",
    custom_intro="Optional custom intro audio/video (UNLIMITED role only)",
    speed="Playback speed multiplier (0.5 to 2.0, default 1.0)",
    volume="Volume adjustment in dB (-10.0 to 10.0, default 0.0)"
)
async def bypass_cmd(
    interaction: discord.Interaction,
    file: discord.Attachment,
    custom_intro: discord.Attachment | None = None,
    speed: float = 1.0,
    volume: float = 0.0
):
    if interaction.guild_id != ALLOWED_GUILD_ID:
        await interaction.response.send_message("This command is locked to the authorized server.", ephemeral=True)
        return

    unlimited = has_unlimited_role(interaction.user)

    if custom_intro is not None and not unlimited:
        await interaction.response.send_message(
            f"Only users with the **{UNLIMITED_ROLE_NAME}** role can upload a custom intro.",
            ephemeral=True
        )
        return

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
        in_path = os.path.join(tmpdir, f"main_{file.filename}")
        out_filename = f"{os.path.splitext(file.filename)[0]}.mp3"
        out_path = os.path.join(tmpdir, out_filename)

        await file.save(in_path)

        # Verify required intro files exist
        required_intros = [INTRO_FILE_1] if unlimited else [INTRO_FILE_1, INTRO_FILE_2]
        missing = [f for f in required_intros if not os.path.exists(f)]
        if missing:
            await interaction.followup.send(
                f"Error: Missing required intro file(s): `{', '.join(missing)}`",
                ephemeral=True
            )
            return

        # Build track order:
        # 1. intro1.mp3 always plays first
        inputs = [INTRO_FILE_1]

        # 2. If UNLIMITED, skip INTRO_FILE_2 and optionally add custom_intro after intro1.mp3
        if unlimited:
            if custom_intro is not None:
                if custom_intro.content_type and custom_intro.content_type.startswith("image/"):
                    await interaction.followup.send("Images are not allowed for `custom_intro`.", ephemeral=True)
                    return
                custom_intro_path = os.path.join(tmpdir, f"cintro_{custom_intro.filename}")
                await custom_intro.save(custom_intro_path)
                inputs.append(custom_intro_path)
        else:
            # Standard users get custom_k5_intro.ogg after intro1.mp3
            inputs.append(INTRO_FILE_2)

        # 3. Main uploaded audio plays last
        inputs.append(in_path)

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

@bot.tree.command(name="test", description="Check if an audio file works and if it is copyrighted on Shazam")
@app_commands.describe(file="Upload an audio file to test")
async def test_cmd(interaction: discord.Interaction, file: discord.Attachment):
    if interaction.guild_id != ALLOWED_GUILD_ID:
        await interaction.response.send_message("This command is locked to the authorized server.", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, file.filename)
        await file.save(in_path)

        is_playable, duration = await asyncio.to_thread(check_audio_stream, in_path)
        fingerprint_result = None
        if is_playable:
            fingerprint_result = await recognize_with_shazam(in_path)

        verdict = get_simple_verdict(is_playable, duration, fingerprint_result)
        await interaction.followup.send(content=verdict)

if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
