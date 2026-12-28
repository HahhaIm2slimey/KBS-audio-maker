import os
import io
import json
import asyncio
import tempfile
import subprocess
import unicodedata
from datetime import datetime, timezone
from collections import defaultdict
from PIL import Image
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

# --- IMAGE SQUISH PROCESSING (/decal) ---
def squish_image_bytes(image_bytes: bytes, target_height: int) -> io.BytesIO:
    with Image.open(io.BytesIO(image_bytes)) as img:
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA")
        orig_w, _ = img.size
        squished = img.resize((orig_w, target_height), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        squished.save(out, format="PNG")
        out.seek(0)
        return out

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
# --- AUDIO CHECK & SHAZAM RECOGNITION ---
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

def extract_shazam_sample(input_path: str, sample_path: str) -> bool:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", input_path,
        "-t", "15",
        "-ac", "1",
        "-ar", "44100",
        sample_path
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.returncode == 0 and os.path.exists(sample_path)

async def recognize_with_shazam(file_path: str) -> tuple[str, str | None]:
    try:
        async with Shazam() as shazam:
            out = await shazam.recognize(file_path)
            if isinstance(out, dict):
                track = out.get("track")
                if track:
                    title = track.get("title", "Unknown")
                    artist = track.get("subtitle", "Unknown")
                    return "match", f"{artist} - {title}"
                return "clear", None
            track = getattr(out, "track", None)
            if track:
                title = getattr(track, "title", "Unknown")
                artist = getattr(track, "subtitle", "Unknown")
                return "match", f"{artist} - {title}"
            return "clear", None
    except Exception as e:
        print(f"Shazam scan error: {e}")
        return "error", str(e)

def build_copyright_embed(
    filename: str,
    file_size_bytes: int,
    is_playable: bool,
    status: str,
    track_info: str | None
) -> discord.Embed:
    size_kb = f"{file_size_bytes / 1024:.1f} KB"

    if not is_playable:
        embed = discord.Embed(
            title="[ ERROR ] Invalid Audio File",
            description=(
                "```\nSHAZAM RESULT : UNABLE TO READ AUDIO\n```\n"
                "FFprobe could not find a valid audio stream in this file.\n\n"
                "> Make sure the file is not corrupted or muted."
            ),
            color=discord.Color.red(),
            timestamp=datetime.now(timezone.utc)
        )
        embed.add_field(name="File", value=f"`{filename}`", inline=False)
        embed.add_field(name="Size", value=f"`{size_kb}`", inline=False)
        embed.add_field(name="Recommendation", value="`Re-export as MP3/OGG and retry`", inline=False)
        embed.set_footer(text="Powered by Shazam")
        return embed

    if status == "match":
        embed = discord.Embed(
            title="[ FLAGGED ] Copyright Match Found",
            description=(
                f"```\nSHAZAM RESULT : {track_info}\n```\n"
                "Shazam identified a registered commercial recording in this audio.\n\n"
                "> Uploading copyrighted audio directly to Roblox risks moderation or removal."
            ),
            color=discord.Color.red(),
            timestamp=datetime.now(timezone.utc)
        )
        embed.add_field(name="File", value=f"`{filename}`", inline=False)
        embed.add_field(name="Size", value=f"`{size_kb}`", inline=False)
        embed.add_field(name="Recommendation", value="`High copyright risk — modify before uploading`", inline=False)
        embed.set_footer(text="Powered by Shazam")
        return embed

    if status == "clear":
        embed = discord.Embed(
            title="[ CLEAR ] No Copyright Match",
            description=(
                "```\nSHAZAM RESULT : NO MATCH FOUND\n```\n"
                "Shazam could not identify this audio in its database.\n\n"
                "> This audio is likely safe to upload on Roblox.\n\n"
                "```\n- Note: \"no match\" does not guarantee 100% copyright-free.\n"
                "  Some lesser-known tracks may not be in Shazam's index.\n```"
            ),
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc)
        )
        embed.add_field(name="File", value=f"`{filename}`", inline=False)
        embed.add_field(name="Size", value=f"`{size_kb}`", inline=False)
        embed.add_field(name="Recommendation", value="`Safe to upload — monitor after publishing`", inline=False)
        embed.set_footer(text="Powered by Shazam")
        return embed

    embed = discord.Embed(
        title="[ WARNING ] Shazam Scan Incomplete",
        description=(
            "```\nSHAZAM RESULT : CONNECTION / SCAN ERROR\n```\n"
            "Shazam could not complete the scan right now.\n\n"
            "> Try running `/copyright_check` again in a few seconds."
        ),
        color=discord.Color.orange(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.add_field(name="File", value=f"`{filename}`", inline=False)
    embed.add_field(name="Size", value=f"`{size_kb}`", inline=False)
    embed.add_field(name="Recommendation", value="`Retry scan before uploading`", inline=False)
    embed.set_footer(text="Powered by Shazam")
    return embed
# --- BOT SETUP ---
class AudioBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        guild = discord.Object(id=ALLOWED_GUILD_ID)
        # Clear any old global commands so duplicates never appear
        self.tree.clear_commands(guild=None)
        await self.tree.sync(guild=None)
        # Sync commands strictly to the authorized guild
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
@bot.tree.command(
    name="bypass",
    description="Process audio with intros into an MP3 file",
    guild=discord.Object(id=ALLOWED_GUILD_ID)
)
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

        required_intros = [INTRO_FILE_1] if unlimited else [INTRO_FILE_1, INTRO_FILE_2]
        missing = [f for f in required_intros if not os.path.exists(f)]
        if missing:
            await interaction.followup.send(
                f"Error: Missing required intro file(s): `{', '.join(missing)}`",
                ephemeral=True
            )
            return

        inputs = [INTRO_FILE_1]

        if unlimited:
            if custom_intro is not None:
                if custom_intro.content_type and custom_intro.content_type.startswith("image/"):
                    await interaction.followup.send("Images are not allowed for `custom_intro`.", ephemeral=True)
                    return
                custom_intro_path = os.path.join(tmpdir, f"cintro_{custom_intro.filename}")
                await custom_intro.save(custom_intro_path)
                inputs.append(custom_intro_path)
        else:
            inputs.append(INTRO_FILE_2)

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
@bot.tree.command(
    name="decal",
    description="Squish an image into a horizontal strip for Roblox decals (UNLIMITED role only)",
    guild=discord.Object(id=ALLOWED_GUILD_ID)
)
@app_commands.describe(
    image="Upload the image you want to squish",
    height="Target pixel height (45 to 100, default 45)"
)
@app_commands.choices(height=[
    app_commands.Choice(name="45px", value=45),
    app_commands.Choice(name="50px", value=50),
    app_commands.Choice(name="55px", value=55),
    app_commands.Choice(name="60px", value=60),
    app_commands.Choice(name="65px", value=65),
    app_commands.Choice(name="70px", value=70),
    app_commands.Choice(name="75px", value=75),
    app_commands.Choice(name="80px", value=80),
    app_commands.Choice(name="90px", value=90),
    app_commands.Choice(name="95px", value=95),
    app_commands.Choice(name="100px", value=100),
])
async def decal_cmd(
    interaction: discord.Interaction,
    image: discord.Attachment,
    height: app_commands.Choice[int] | None = None
):
    if interaction.guild_id != ALLOWED_GUILD_ID:
        await interaction.response.send_message("This command is locked to the authorized server.", ephemeral=True)
        return

    if not has_unlimited_role(interaction.user):
        await interaction.response.send_message(
            f"Only users with the **{UNLIMITED_ROLE_NAME}** role can use `/decal`.",
            ephemeral=True
        )
        return

    valid_exts = (".png", ".jpg", ".jpeg", ".webp")
    is_image = (image.content_type and image.content_type.startswith("image/")) or image.filename.lower().endswith(valid_exts)
    if not is_image:
        await interaction.response.send_message("Please upload a valid image file (PNG, JPG, WEBP).", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)

    target_height = height.value if height else 45
    try:
        raw_bytes = await image.read()
        squished_io = await asyncio.to_thread(squish_image_bytes, raw_bytes, target_height)
        out_name = f"{os.path.splitext(image.filename)[0]}_decal_{target_height}px.png"
        await interaction.followup.send(
            content=f"Done! Squished to **{target_height}px** height (**UNLIMITED**).",
            file=discord.File(squished_io, filename=out_name)
        )
    except Exception as e:
        await interaction.followup.send(f"Image processing error: `{e}`", ephemeral=True)

@bot.tree.command(
    name="copyright_check",
    description="Scan an audio file with Shazam to check for copyright matches",
    guild=discord.Object(id=ALLOWED_GUILD_ID)
)
@app_commands.describe(file="Upload an audio file to scan with Shazam")
async def copyright_check_cmd(interaction: discord.Interaction, file: discord.Attachment):
    if interaction.guild_id != ALLOWED_GUILD_ID:
        await interaction.response.send_message("This command is locked to the authorized server.", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, file.filename)
        sample_path = os.path.join(tmpdir, "shazam_sample.wav")
        await file.save(in_path)

        is_playable, _ = await asyncio.to_thread(check_audio_stream, in_path)
        status = "error"
        track_info = None

        if is_playable:
            trimmed = await asyncio.to_thread(extract_shazam_sample, in_path, sample_path)
            scan_target = sample_path if trimmed else in_path
            status, track_info = await recognize_with_shazam(scan_target)

        embed = build_copyright_embed(
            filename=file.filename,
            file_size_bytes=file.size,
            is_playable=is_playable,
            status=status,
            track_info=track_info
        )
        await interaction.followup.send(embed=embed)

if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
