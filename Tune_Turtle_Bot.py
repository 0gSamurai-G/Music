import discord
from discord.ext import tasks
import asyncio
from dotenv import load_dotenv
import os
import re
import wavelink

load_dotenv()

TOKEN = os.getenv("DISCORD_BOT_TOKEN")
LAVALINK_HOST = os.getenv("LAVALINK_HOST", "127.0.0.1")
LAVALINK_PORT = int(os.getenv("LAVALINK_PORT", 2333))
LAVALINK_PASSWORD = os.getenv("LAVALINK_PASSWORD", "pass123")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True  # needed to check roles properly
bot = discord.Client(intents=intents)
tree = discord.app_commands.CommandTree(bot)

IDLE_TIMEOUT = 300  # 5 minutes in seconds
idle_since: dict[int, float | None] = {}  # guild_id -> timestamp or None
inviter_per_guild: dict[int, int] = {}  # guild_id -> user_id who invited bot last


class MusicPlayer(wavelink.Player):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.nowplaying_message: discord.Message | None = None

    @property
    def playing_now(self) -> bool:
        return self.current is not None and not self.paused


@bot.event
async def setup_hook():
    node = wavelink.Node(
        uri=f"http://{LAVALINK_HOST}:{LAVALINK_PORT}",
        password=LAVALINK_PASSWORD,
    )
    await wavelink.Pool.connect(client=bot, nodes=[node])
    await tree.sync()


@bot.event
async def on_wavelink_node_ready(payload: wavelink.NodeReadyEventPayload):
    node = payload.node
    print(f"✅ Lavalink Node '{node.identifier}' online! 🎵")


@bot.event
async def on_ready():
    print(f"✅ {bot.user} ready!")
    print(f"📊 Guilds: {len(bot.guilds)}")
    update_progress.start()
    check_idle_players.start()


@bot.event
async def on_wavelink_track_end(payload: wavelink.TrackEndEventPayload):
    player = payload.player
    if player is None or not isinstance(player, MusicPlayer):
        return

    msg = getattr(player, "nowplaying_message", None)
    if isinstance(msg, discord.Message):
        try:
            await msg.delete()
        except discord.HTTPException:
            pass
        player.nowplaying_message = None

    if str(payload.reason).upper() != "FINISHED":
        return

    guild = player.guild
    if guild is None:
        return

    if len(player.queue) > 0:
        next_track = player.queue.get()
        await player.play(next_track)

        length = next_track.length or 0
        embed = discord.Embed(title="🎵 Now Playing", color=0x1db954)
        embed.description = f"**[{next_track.title}]({next_track.uri})**"
        embed.add_field(
            name="Progress",
            value=f"{format_time(0)} / {format_time(length)}\n"
                  f"{make_progress_bar(0, length)}",
            inline=False,
        )

        thumb = get_youtube_thumbnail(next_track)
        if thumb:
            embed.set_thumbnail(url=thumb)

        view = MusicControls()

        channel = msg.channel if isinstance(msg, discord.Message) else None
        if channel is None:
            channel = discord.utils.get(
                guild.text_channels,
                permissions__send_messages=True,
            )

        if channel is not None:
            new_msg = await channel.send(embed=embed, view=view)
            player.nowplaying_message = new_msg

        idle_since[guild.id] = None
    else:
        idle_since[guild.id] = asyncio.get_event_loop().time()


# ---------- permission helpers ----------

def _vc_members_without_bot(vc: discord.VoiceChannel) -> list[discord.Member]:
    return [
        m for m in vc.members
        if isinstance(m, discord.Member) and m.id != bot.user.id
    ]


def _is_admin_or_mod(m: discord.Member) -> bool:
    if m.guild_permissions.administrator:
        return True
    return any(
        r.name.lower() in ("admin", "administrator", "mod", "moderator")
        for r in m.roles
    )


def user_can_control(interaction: discord.Interaction) -> bool:
    """
    Button rules:
    - Only members in the SAME VC as the bot can control.
    - If there is any admin/mod in that VC, only admins/mods can control.
    - If there is NO admin/mod in that VC, the highest-ranked member
      (by top role position) can control.
    - Additionally, the original inviter always counts as allowed if they
      are still in the VC.
    """
    guild = interaction.guild
    user = interaction.user
    if guild is None or not isinstance(user, discord.Member):
        return False

    voice = user.voice
    if not voice or not voice.channel:
        return False

    vc = voice.channel

    # Bot must be in same VC
    bot_vc = guild.voice_client
    if not bot_vc or bot_vc.channel != vc:
        return False

    members = _vc_members_without_bot(vc)
    if not members:
        return False

    admins_mods = [m for m in members if _is_admin_or_mod(m)]

    # If any admin/mod present, only they + inviter can control
    if admins_mods:
        if user in admins_mods:
            return True
        inviter_id = inviter_per_guild.get(guild.id)
        if inviter_id is not None and any(m.id == inviter_id for m in members) and user.id == inviter_id:
            return True
        return False

    # No admin/mod -> inviter OR highest-ranked member can control
    inviter_id = inviter_per_guild.get(guild.id)

    inviter_member = None
    if inviter_id is not None:
        for m in members:
            if m.id == inviter_id:
                inviter_member = m
                break

    if inviter_member is not None:
        return user.id == inviter_member.id

    # Fall back to top role
    def top_pos(m: discord.Member) -> int:
        return max((r.position for r in m.roles), default=-1)

    leader = max(members, key=top_pos)
    return leader.id == user.id


def user_is_highest_authority(interaction: discord.Interaction) -> bool:
    """Used for /leave restriction."""
    guild = interaction.guild
    user = interaction.user
    if guild is None or not isinstance(user, discord.Member):
        return False

    vc = guild.voice_client.channel if guild.voice_client else None
    if vc is None or not isinstance(vc, discord.VoiceChannel):
        return False

    members = _vc_members_without_bot(vc)
    if not members:
        return False

    admins_mods = [m for m in members if _is_admin_or_mod(m)]

    if admins_mods:
        group = admins_mods
    else:
        group = members

    def top_pos(m: discord.Member) -> int:
        return max((r.position for r in m.roles), default=-1)

    leader = max(group, key=top_pos)
    return leader.id == user.id


def user_in_same_vc_as_bot(member: discord.Member) -> bool:
    guild = member.guild
    if guild.voice_client is None or not isinstance(guild.voice_client.channel, discord.VoiceChannel):
        return False
    vc = guild.voice_client.channel
    return member in vc.members


# ---------- progress bar helpers ----------

def format_time(ms: int) -> str:
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


def make_progress_bar(position_ms: int, length_ms: int, bar_len: int = 20) -> str:
    if length_ms <= 0:
        return "🔘" + "─" * (bar_len - 1)
    ratio = max(0.0, min(1.0, position_ms / length_ms))
    filled = int(ratio * bar_len)
    return "▰" * filled + "▱" * (bar_len - filled)


# ---------- YouTube thumbnail helper ----------

YOUTUBE_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|youtube\.com/embed/)([A-Za-z0-9_-]{11})"
)


def get_youtube_thumbnail(track: wavelink.Playable) -> str | None:
    """Return a YouTube thumbnail URL derived from the video id."""
    uri = getattr(track, "uri", "") or getattr(track, "url", "")
    if isinstance(uri, str):
        m = YOUTUBE_ID_RE.search(uri)
        if m:
            vid = m.group(1)
            return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

    ident = getattr(track, "identifier", None)
    if isinstance(ident, str) and len(ident) == 11:
        return f"https://i.ytimg.com/vi/{ident}/hqdefault.jpg"

    info = getattr(track, "info", None)
    if isinstance(info, dict):
        ident = info.get("identifier")
        if isinstance(ident, str) and len(ident) == 11:
            return f"https://i.ytimg.com/vi/{ident}/hqdefault.jpg"

    return None


# ---------- controls view ----------

class MusicControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    async def _check_perms(self, interaction: discord.Interaction) -> bool:
        if user_can_control(interaction):
            return True

        voice = interaction.user.voice
        if not voice or not voice.channel:
            reason = "You must be in the same voice channel as the bot to control the music."
        else:
            reason = (
                "You are not allowed to control the music. Either an admin/mod is "
                "present (they control the player), or you are not the inviter/highest‑ranked "
                "member in this voice channel."
            )

        await interaction.response.send_message(
            f"❌ {reason}", ephemeral=True
        )
        return False

    @discord.ui.button(label="⏪ 10s", style=discord.ButtonStyle.secondary, row=0)
    async def rewind(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_perms(interaction):
            return

        player: MusicPlayer = interaction.guild.voice_client  # type: ignore
        if not isinstance(player, MusicPlayer) or player.current is None:
            return await interaction.response.send_message(
                "❌ Nothing playing!", ephemeral=True
            )

        pos = player.position or 0
        new_pos = max(0, pos - 10_000)
        await player.seek(new_pos)
        if not interaction.response.is_done():
            await interaction.response.defer()

    @discord.ui.button(label="⏸️", style=discord.ButtonStyle.primary, row=0)
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_perms(interaction):
            return

        player: MusicPlayer = interaction.guild.voice_client  # type: ignore
        if not isinstance(player, MusicPlayer):
            return await interaction.response.send_message(
                "❌ Not connected!", ephemeral=True
            )

        if not player.paused and player.current:
            await player.pause(True)
        elif player.paused and player.current:
            await player.pause(False)
        else:
            return await interaction.response.send_message(
                "❌ Nothing playing!", ephemeral=True
            )

        if not interaction.response.is_done():
            await interaction.response.defer()

    @discord.ui.button(label="⏩ 10s", style=discord.ButtonStyle.secondary, row=0)
    async def forward(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_perms(interaction):
            return

        player: MusicPlayer = interaction.guild.voice_client  # type: ignore
        if not isinstance(player, MusicPlayer) or player.current is None:
            return await interaction.response.send_message(
                "❌ Nothing playing!", ephemeral=True
            )

        pos = player.position or 0
        dur = player.current.length if player.current else 0
        new_pos = min(dur, pos + 10_000)
        await player.seek(new_pos)
        if not interaction.response.is_done():
            await interaction.response.defer()

    @discord.ui.button(label="⏭️", style=discord.ButtonStyle.secondary, row=1)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_perms(interaction):
            return

        player: MusicPlayer = interaction.guild.voice_client  # type: ignore
        if not isinstance(player, MusicPlayer):
            return await interaction.response.send_message(
                "❌ Not connected!", ephemeral=True
            )

        msg = getattr(player, "nowplaying_message", None)
        if isinstance(msg, discord.Message):
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
            player.nowplaying_message = None

        await player.stop()
        await interaction.response.send_message("⏭️ **Skipped**", ephemeral=True)

        if len(player.queue) > 0:
            guild = interaction.guild
            if guild is not None:
                idle_since[guild.id] = None
                next_track = player.queue.get()
                await player.play(next_track)

                length = next_track.length or 0
                embed = discord.Embed(title="🎵 Now Playing", color=0x1db954)
                embed.description = f"**[{next_track.title}]({next_track.uri})**"
                embed.add_field(
                    name="Progress",
                    value=f"{format_time(0)} / {format_time(length)}\n"
                          f"{make_progress_bar(0, length)}",
                    inline=False,
                )

                thumb = get_youtube_thumbnail(next_track)
                if thumb:
                    embed.set_thumbnail(url=thumb)

                view = MusicControls()
                channel = (
                    msg.channel
                    if isinstance(msg, discord.Message)
                    else discord.utils.get(
                        guild.text_channels, permissions__send_messages=True
                    )
                )
                if channel is not None:
                    new_msg = await channel.send(embed=embed, view=view)
                    player.nowplaying_message = new_msg

    @discord.ui.button(label="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def volume_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_perms(interaction):
            return

        player: MusicPlayer = interaction.guild.voice_client  # type: ignore
        if not isinstance(player, MusicPlayer):
            return await interaction.response.send_message(
                "❌ Not connected!", ephemeral=True
            )

        current = getattr(player, "volume", 100)
        new_volume = max(0, current - 10)
        await player.set_volume(new_volume)
        if not interaction.response.is_done():
            await interaction.response.defer()

    @discord.ui.button(label="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def volume_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_perms(interaction):
            return

        player: MusicPlayer = interaction.guild.voice_client  # type: ignore
        if not isinstance(player, MusicPlayer):
            return await interaction.response.send_message(
                "❌ Not connected!", ephemeral=True
            )

        current = getattr(player, "volume", 100)
        new_volume = min(150, current + 10)
        await player.set_volume(new_volume)
        if not interaction.response.is_done():
            await interaction.response.defer()


# ---------- background updater ----------

@tasks.loop(seconds=1)
async def update_progress():
    for guild in bot.guilds:
        vc = guild.voice_client
        if not isinstance(vc, MusicPlayer):
            continue
        player: MusicPlayer = vc
        if not player.current or not player.nowplaying_message:
            continue

        pos = player.position or 0
        length = player.current.length or 0
        bar = make_progress_bar(pos, length)
        value = f"{format_time(pos)} / {format_time(length)}\n{bar}"

        embed = player.nowplaying_message.embeds[0]

        if embed.fields:
            embed.set_field_at(0, name="Progress", value=value, inline=False)
        else:
            embed.add_field(name="Progress", value=value, inline=False)

        try:
            await player.nowplaying_message.edit(embed=embed)
        except discord.HTTPException:
            pass


@update_progress.before_loop
async def before_update():
    await bot.wait_until_ready()


@tasks.loop(seconds=30)
async def check_idle_players():
    now = asyncio.get_event_loop().time()
    for guild in bot.guilds:
        vc = guild.voice_client
        if not isinstance(vc, MusicPlayer):
            continue

        player: MusicPlayer = vc

        if player.current or len(player.queue) > 0:
            idle_since[guild.id] = None
            continue

        start = idle_since.get(guild.id)
        if start is None:
            idle_since[guild.id] = now
            continue

        if now - start >= IDLE_TIMEOUT:
            msg = getattr(player, "nowplaying_message", None)
            if isinstance(msg, discord.Message):
                try:
                    await msg.delete()
                except discord.HTTPException:
                    pass
                player.nowplaying_message = None

            try:
                player.queue.clear()
            except AttributeError:
                while len(player.queue) > 0:
                    player.queue.get()

            await player.disconnect()
            idle_since[guild.id] = None


@check_idle_players.before_loop
async def before_idle_check():
    await bot.wait_until_ready()


# ---------- helpers for command restrictions ----------

def bot_is_free(guild: discord.Guild) -> bool:
    vc = guild.voice_client
    if vc is None:
        return True
    if not isinstance(vc.channel, discord.VoiceChannel):
        return True
    members = _vc_members_without_bot(vc.channel)
    return len(members) == 0


def ensure_user_in_same_vc(interaction: discord.Interaction) -> bool:
    """Return True if user is in same VC as bot (or bot is not in VC)."""
    guild = interaction.guild
    user = interaction.user
    if guild is None or not isinstance(user, discord.Member):
        return False

    vc = guild.voice_client
    if vc is None or not isinstance(vc.channel, discord.VoiceChannel):
        return True  # bot not in VC yet: allow
    return user_in_same_vc_as_bot(user)


# ---------- slash commands ----------

@tree.command(name="join", description="Join your voice channel")
async def join(interaction: discord.Interaction):
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await interaction.response.send_message(
            "❌ **Join a voice channel first!**", ephemeral=True
        )

    guild = interaction.guild
    assert guild is not None

    # Bot can't be "stolen" if already in a VC with people
    if not bot_is_free(guild):
        return await interaction.response.send_message(
            "❌ The music bot is already being used in another voice channel.",
            ephemeral=True,
        )

    if guild.voice_client:
        await guild.voice_client.disconnect()

    channel = interaction.user.voice.channel
    player: MusicPlayer = await channel.connect(cls=MusicPlayer)  # type: ignore
    idle_since[guild.id] = None
    inviter_per_guild[guild.id] = interaction.user.id
    await interaction.response.send_message(f"✅ **Connected to {player.channel}** 🎵")


@tree.command(name="play", description="Play a track by search (uses queue)")
async def play(interaction: discord.Interaction, search: str):
    guild = interaction.guild
    if guild is None:
        return await interaction.response.send_message(
            "❌ Guild not found.", ephemeral=True
        )

    # User must be in same VC as bot if bot already connected
    if not ensure_user_in_same_vc(interaction):
        return await interaction.response.send_message(
            "❌ You must be in the same voice channel as the bot to use /play.",
            ephemeral=True,
        )

    if not guild.voice_client:
        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.response.send_message(
                "❌ **Join a voice channel first!**", ephemeral=True
            )
        channel = interaction.user.voice.channel
        if not bot_is_free(guild):
            return await interaction.response.send_message(
                "❌ The music bot is already being used in another voice channel.",
                ephemeral=True,
            )
        player: MusicPlayer = await channel.connect(cls=MusicPlayer)  # type: ignore
        inviter_per_guild[guild.id] = interaction.user.id
    else:
        player: MusicPlayer = guild.voice_client  # type: ignore

    idle_since[guild.id] = None

    tracks: wavelink.Search = await wavelink.Playable.search(search)
    if not tracks:
        return await interaction.response.send_message(
            "❌ **No tracks found!**", ephemeral=True
        )

    track = tracks[0]
    player.queue.put(track)

    if not player.current:
        next_track = player.queue.get()
        await player.play(next_track)
        playing_now = True
    else:
        playing_now = False

    if playing_now:
        length = track.length or 0
        embed = discord.Embed(title="🎵 Now Playing", color=0x1db954)
        embed.description = f"**[{track.title}]({track.uri})**"
        embed.add_field(
            name="Progress",
            value=f"{format_time(0)} / {format_time(length)}\n"
                  f"{make_progress_bar(0, length)}",
            inline=False,
        )

        thumb = get_youtube_thumbnail(track)
        print("Artwork URL:", thumb)
        if thumb:
            embed.set_thumbnail(url=thumb)

        view = MusicControls()
        await interaction.response.send_message(embed=embed, view=view)
        msg = await interaction.original_response()
        player.nowplaying_message = msg
    else:
        await interaction.response.send_message(
            f"✅ **Queued:** {track.title}", ephemeral=True
        )


@tree.command(name="playlist", description="Creates a new playlist of 5 songs")
async def playlist(interaction: discord.Interaction, query: str):
    guild = interaction.guild
    if guild is None:
        return await interaction.response.send_message(
            "❌ Guild not found.", ephemeral=True
        )

    if not ensure_user_in_same_vc(interaction):
        return await interaction.response.send_message(
            "❌ You must be in the same voice channel as the bot to use /playlist.",
            ephemeral=True,
        )

    if not guild.voice_client:
        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.response.send_message(
                "❌ **Join a voice channel first!**", ephemeral=True
            )
        channel = interaction.user.voice.channel
        if not bot_is_free(guild):
            return await interaction.response.send_message(
                "❌ The music bot is already being used in another voice channel.",
                ephemeral=True,
            )
        player: MusicPlayer = await channel.connect(cls=MusicPlayer)  # type: ignore
        inviter_per_guild[guild.id] = interaction.user.id
    else:
        player: MusicPlayer = guild.voice_client  # type: ignore

    idle_since[guild.id] = None

    tracks: wavelink.Search = await wavelink.Playable.search(query)
    if not tracks or len(tracks) == 0:
        return await interaction.response.send_message(
            f"❌ **No tracks found for '{query}'!**", ephemeral=True
        )

    playlist_tracks = tracks[:5]
    added_count = 0

    for t in playlist_tracks:
        player.queue.put(t)
        added_count += 1

    track_list = [f"**{i+1}.** {t.title}" for i, t in enumerate(playlist_tracks)]
    desc = "\n".join(track_list)

    embed = discord.Embed(
        title=f"📀 **Playlist Added** ({added_count}/5 tracks)",
        description=f"**Query:** `{query}`\n\n**Added to queue:**\n{desc}",
        color=0x1db954,
    )

    if not player.current:
        first_track = player.queue.get()
        await player.play(first_track)
        embed.set_footer(text="▶️ Started playing first track!")

        length = first_track.length or 0
        now_embed = discord.Embed(title="🎵 Now Playing", color=0x1db954)
        now_embed.description = f"**[{first_track.title}]({first_track.uri})**"
        now_embed.add_field(
            name="Progress",
            value=f"{format_time(0)} / {format_time(length)}\n"
                  f"{make_progress_bar(0, length)}",
            inline=False,
        )
        thumb = get_youtube_thumbnail(first_track)
        if thumb:
            now_embed.set_thumbnail(url=thumb)

        view = MusicControls()

        now_channel = interaction.channel
        if now_channel is None:
            now_channel = (
                discord.utils.get(guild.text_channels, name="general")
                or discord.utils.get(guild.text_channels, name="music")
                or next((ch for ch in guild.text_channels), None)
            )

        if now_channel:
            now_msg = await now_channel.send(embed=now_embed, view=view)
            player.nowplaying_message = now_msg
    else:
        embed.set_footer(text="⏭️ Will play after current track")

    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="queue", description="Show the current music queue")
async def queue(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or not guild.voice_client:
        return await interaction.response.send_message(
            "❌ **Not connected to voice!**", ephemeral=True
        )

    if not ensure_user_in_same_vc(interaction):
        return await interaction.response.send_message(
            "❌ You must be in the same voice channel as the bot to view the queue.",
            ephemeral=True,
        )

    player: MusicPlayer = guild.voice_client  # type: ignore
    if not isinstance(player, MusicPlayer):
        return await interaction.response.send_message(
            "❌ **Player not ready!**", ephemeral=True
        )

    if len(player.queue) == 0:
        return await interaction.response.send_message(
            "📭 **Queue is empty.**", ephemeral=True
        )

    lines = []
    for idx, track in enumerate(list(player.queue), start=1):
        title = getattr(track, "title", "Unknown")
        lines.append(f"**{idx}.** {title}")

    desc = "\n".join(lines)
    embed = discord.Embed(title="📃 Queue", description=desc[:4000], color=0x1db954)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="splay", description="Play from a Spotify link using LavaSrc (queued)")
async def splay(interaction: discord.Interaction, url: str):
    guild = interaction.guild
    if guild is None:
        return await interaction.response.send_message(
            "❌ Guild not found.", ephemeral=True
        )

    if not ensure_user_in_same_vc(interaction):
        return await interaction.response.send_message(
            "❌ You must be in the same voice channel as the bot to use /splay.",
            ephemeral=True,
        )

    if not guild.voice_client:
        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.response.send_message(
                "❌ **Join a voice channel first!**", ephemeral=True
            )
        channel = interaction.user.voice.channel
        if not bot_is_free(guild):
            return await interaction.response.send_message(
                "❌ The music bot is already being used in another voice channel.",
                ephemeral=True,
            )
        player: MusicPlayer = await channel.connect(cls=MusicPlayer)  # type: ignore
        inviter_per_guild[guild.id] = interaction.user.id
    else:
        player: MusicPlayer = guild.voice_client  # type: ignore

    idle_since[guild.id] = None

    search: wavelink.Search = await wavelink.Playable.search(url)
    if not search:
        return await interaction.response.send_message(
            "❌ **No tracks found for that Spotify link!**", ephemeral=True
        )

    if isinstance(search, wavelink.Playlist):
        tracks = list(search.tracks)
    else:
        tracks = [search[0]]

    track = tracks[0]
    player.queue.put(track)

    if not player.current:
        next_track = player.queue.get()
        await player.play(next_track)
        playing_now = True
    else:
        playing_now = False

    if playing_now:
        length = track.length or 0
        embed = discord.Embed(title="🎵 Now Playing (Spotify)", color=0x1db954)
        embed.description = f"**[{track.title}]({track.uri})**"
        embed.add_field(
            name="Progress",
            value=f"{format_time(0)} / {format_time(length)}\n"
                  f"{make_progress_bar(0, length)}",
            inline=False,
        )

        view = MusicControls()
        await interaction.response.send_message(embed=embed, view=view)
        msg = await interaction.original_response()
        player.nowplaying_message = msg
    else:
        await interaction.response.send_message(
            f"✅ **Queued (Spotify):** {track.title}", ephemeral=True
        )


@tree.command(name="leave", description="Disconnect from the voice channel")
async def leave(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or not guild.voice_client:
        return await interaction.response.send_message(
            "❌ **Not connected to voice!**", ephemeral=True
        )

    # Only highest authority in VC can /leave when others are present
    vc = guild.voice_client.channel
    if isinstance(vc, discord.VoiceChannel):
        human_members = _vc_members_without_bot(vc)
    else:
        human_members = []

    if human_members and not user_is_highest_authority(interaction):
        return await interaction.response.send_message(
            "❌ Only the highest authority in this voice channel can use /leave.",
            ephemeral=True,
        )

    player: MusicPlayer = guild.voice_client  # type: ignore

    msg = getattr(player, "nowplaying_message", None)
    if isinstance(msg, discord.Message):
        try:
            await msg.delete()
        except discord.HTTPException:
            pass
        player.nowplaying_message = None

    try:
        player.queue.clear()
    except AttributeError:
        while len(player.queue) > 0:
            player.queue.get()

    idle_since[guild.id] = None
    await player.disconnect()
    await interaction.response.send_message("👋 **Disconnected!**")


if __name__ == "__main__":
    if not TOKEN:
        print("❌ Set DISCORD_BOT_TOKEN in .env!")
        exit(1)
    bot.run(TOKEN)
