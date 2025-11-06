import os
from typing import Any, List, Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from music.player import MusicPlayer, RepeatMode, Track, coerce_duration, fetch_tracks
from music.playlist_store import PlaylistStore
from music.channel_store import AllowedChannelStore

load_dotenv()

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.voice_states = True
intents.members = True

bot = commands.Bot(command_prefix=commands.when_mentioned_or("!"), intents=intents, help_command=None)
playlist_store = PlaylistStore()
allowed_channel_store = AllowedChannelStore()

def get_player(guild: discord.Guild) -> MusicPlayer:
    if not hasattr(bot, "music_players"):
        bot.music_players = {}
    player = bot.music_players.get(guild.id)
    if player:
        return player
    player = MusicPlayer(bot, guild)
    bot.music_players[guild.id] = player
    return player

async def require_guild(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        if interaction.response.is_done():
            await interaction.followup.send("This command can only be used inside a server.", ephemeral=True)
        else:
            await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
        return False
    return True

async def require_allowed_channel(interaction: discord.Interaction) -> bool:
    guild = interaction.guild
    channel = interaction.channel
    if guild is None or channel is None:
        return False
    allowed_channels = await allowed_channel_store.list_channels(guild.id)
    if not allowed_channels:
        return True
    channel_id = getattr(channel, "id", None)
    parent_id = getattr(channel, "parent_id", None)
    allowed_set = set(allowed_channels)
    if (channel_id and channel_id in allowed_set) or (parent_id and parent_id in allowed_set):
        return True
    message = "This channel is not authorized for bot commands."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)
    return False


async def require_command_context(interaction: discord.Interaction) -> bool:
    if not await require_guild(interaction):
        return False
    return await require_allowed_channel(interaction)

@bot.event
async def on_ready() -> None:
    await bot.tree.sync()
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="/play"))
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")

@bot.tree.command(name="play", description="Play a song, playlist, or search query from YouTube or SoundCloud")
@app_commands.describe(query="URL or search text")
async def play_command(interaction: discord.Interaction, query: str) -> None:
    if not await require_command_context(interaction):
        return
    await interaction.response.defer(thinking=True)
    guild = interaction.guild
    player = get_player(guild)
    player.text_channel = interaction.channel  # type: ignore[assignment]
    if not await player.ensure_voice(interaction):
        return
    try:
        tracks = await fetch_tracks(query, interaction.user.id)
    except Exception as exc:  # pragma: no cover - network/audio errors
        await interaction.followup.send(f"Failed to load audio: {exc}")
        return
    if not tracks:
        await interaction.followup.send("No results found for that query.")
        return
    await player.enqueue_many(tracks)
    await player.refresh_now_playing(force_new=True)
    if len(tracks) == 1:
        await interaction.followup.send(f"Queued **{tracks[0].title}**.")
    else:
        await interaction.followup.send(f"Queued **{len(tracks)}** tracks from that playlist.")
    await player.start_playback(interaction)

@bot.tree.command(name="queue", description="Show the upcoming queue")
async def queue_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    player.text_channel = interaction.channel  # keep embed anchored
    if player.current is None and not player.queue:
        await interaction.response.send_message("The queue is empty.")
        return
    embed = discord.Embed(title="Current Queue", color=0x7289DA)
    if player.current:
        embed.add_field(name="Now Playing", value=player.current.title, inline=False)
    formatted = player.formatted_queue()
    if formatted:
        embed.add_field(name="Up Next", value="\n".join(formatted[:10]), inline=False)
    else:
        embed.add_field(name="Up Next", value="No upcoming tracks.", inline=False)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="skip", description="Skip the current song")
async def skip_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    await player.skip(interaction)

@bot.tree.command(name="pause", description="Pause playback")
async def pause_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    voice = interaction.guild.voice_client
    if voice and voice.is_playing():
        voice.pause()
        await interaction.response.send_message("Playback paused.")
    else:
        await interaction.response.send_message("Nothing is playing right now.")

@bot.tree.command(name="resume", description="Resume playback")
async def resume_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    voice = interaction.guild.voice_client
    if voice and voice.is_paused():
        voice.resume()
        await interaction.response.send_message("Playback resumed.")
    else:
        await interaction.response.send_message("Nothing is paused.")

@bot.tree.command(name="shuffle", description="Shuffle the queued songs")
async def shuffle_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    await player.shuffle()
    await interaction.response.send_message("Queue shuffled.")

@bot.tree.command(name="cp", description="Show the currently playing track")
async def cp_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    track = player.current
    if not track:
        await interaction.response.send_message("Nothing is playing right now.")
        return
    embed = discord.Embed(title="Currently Playing", description=f"[{track.title}]({track.webpage_url})", color=0x5865F2)
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    if track.duration:
        minutes, seconds = divmod(track.duration, 60)
        embed.add_field(name="Duration", value=f"{minutes}:{seconds:02d}")
    embed.add_field(name="Requested by", value=f"<@{track.requester_id}>")
    embed.add_field(name="Source", value=track.source)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="volume", description="View or change the volume (1-200%)")
@app_commands.describe(amount="Leave empty to view current volume")
async def volume_command(interaction: discord.Interaction, amount: Optional[int] = None) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    if amount is None:
        await interaction.response.send_message(f"Current volume: {int(player.volume * 100)}%")
        return
    clamped = max(1, min(amount, 200))
    await player.set_volume(clamped / 100)
    await interaction.response.send_message(f"Volume set to {clamped}%")

@bot.tree.command(name="stop", description="Stop playback and clear the queue")
async def stop_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    await player.stop(interaction)

repeat_choices = [
    app_commands.Choice(name="Off", value=RepeatMode.NONE.value),
    app_commands.Choice(name="Repeat Song", value=RepeatMode.ONE.value),
    app_commands.Choice(name="Repeat Queue", value=RepeatMode.ALL.value),
]

@bot.tree.command(name="repeat", description="Toggle repeat mode")
@app_commands.choices(mode=repeat_choices)
@app_commands.describe(mode="Choose repeat mode or leave empty to view current")
async def repeat_command(
    interaction: discord.Interaction, mode: Optional[app_commands.Choice[str]] = None
) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    if mode is None:
        await interaction.response.send_message(f"Repeat mode is `{player.repeat_mode.value}`")
        return
    await player.set_repeat_mode(RepeatMode(mode.value))
    await interaction.response.send_message(f"Repeat mode set to `{mode.value}`")

@bot.tree.command(name="search", description="Search YouTube/SoundCloud without queueing")
@app_commands.describe(query="Search keywords")
async def search_command(interaction: discord.Interaction, query: str) -> None:
    if not await require_command_context(interaction):
        return
    await interaction.response.defer(thinking=True)
    try:
        tracks = await fetch_tracks(f"ytsearch5:{query}", interaction.user.id)
    except Exception as exc:  # pragma: no cover
        await interaction.followup.send(f"Search failed: {exc}")
        return
    if not tracks:
        await interaction.followup.send("No results.")
        return
    embed = discord.Embed(title=f"Search results for '{query}'", color=0x1DB954)
    for idx, track in enumerate(tracks, start=1):
        duration_text = "Live"
        if track.duration:
            minutes, seconds = divmod(track.duration, 60)
            duration_text = f"{minutes}:{seconds:02d}"
        embed.add_field(
            name=f"{idx}. {track.title}", value=f"{duration_text} • {track.source}\n{track.webpage_url}", inline=False
        )
    await interaction.followup.send(embed=embed)

@bot.tree.command(name="next", description="Skip to the next track")
async def next_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    await player.skip(interaction)

@bot.tree.command(name="previous", description="Replay the previous track")
async def previous_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    player = get_player(interaction.guild)
    await player.play_previous(interaction)

playlist_group = app_commands.Group(name="playlist", description="Manage your personal playlists")


class PlaylistPageView(discord.ui.View):
    def __init__(self, user_id: int, name: str, tracks: List[dict[str, Any]], per_page: int = 20) -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.name = name
        self.tracks = tracks
        self.per_page = max(1, per_page)
        self.page = 0

    def total_pages(self) -> int:
        if not self.tracks:
            return 1
        return (len(self.tracks) + self.per_page - 1) // self.per_page

    def build_embed(self) -> discord.Embed:
        self._sync_buttons()
        start = self.page * self.per_page
        end = start + self.per_page
        embed = discord.Embed(
            title=f"{self.name} ({len(self.tracks)} tracks)",
            color=0xFF8800,
        )
        window = self.tracks[start:end] or []
        for idx, item in enumerate(window, start=start + 1):
            title = item.get("title") or item.get("query") or "Unknown track"
            value = item.get("query") or "Unknown source"
            if value and not isinstance(value, str):
                value = str(value)
            if isinstance(value, str) and value and not value.startswith("http"):
                value = item.get("user_query") or value
            embed.add_field(name=f"{idx}. {title}", value=value, inline=False)
        embed.set_footer(text=f"Page {self.page + 1}/{self.total_pages()}")
        if not window:
            embed.description = "No tracks to display."
        return embed

    def _sync_buttons(self) -> None:
        total = self.total_pages()
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                if child.custom_id == "playlist_prev":
                    child.disabled = self.page <= 0
                elif child.custom_id == "playlist_next":
                    child.disabled = self.page >= total - 1

    async def _ensure_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the playlist owner can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary, custom_id="playlist_prev")
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._ensure_author(interaction):
            return
        if self.page <= 0:
            await interaction.response.send_message("Already at the first page.", ephemeral=True)
            return
        self.page -= 1
        embed = self.build_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary, custom_id="playlist_next")
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._ensure_author(interaction):
            return
        if self.page >= self.total_pages() - 1:
            await interaction.response.send_message("Already at the last page.", ephemeral=True)
            return
        self.page += 1
        embed = self.build_embed()
        await interaction.response.edit_message(embed=embed, view=self)

@playlist_group.command(name="create", description="Create a playlist")
@app_commands.describe(name="Playlist name")
async def playlist_create(interaction: discord.Interaction, name: str) -> None:
    if not await require_command_context(interaction):
        return
    created = await playlist_store.create_playlist(interaction.user.id, name)
    if created:
        await interaction.response.send_message(f"Playlist **{name}** created.")
    else:
        await interaction.response.send_message("That playlist already exists or the name is invalid.")

@playlist_group.command(name="delete", description="Delete one of your playlists")
@app_commands.describe(name="Playlist name")
async def playlist_delete(interaction: discord.Interaction, name: str) -> None:
    if not await require_command_context(interaction):
        return
    deleted = await playlist_store.delete_playlist(interaction.user.id, name)
    if deleted:
        await interaction.response.send_message(f"Playlist **{name}** deleted.")
    else:
        await interaction.response.send_message("Playlist not found.")

@playlist_group.command(name="add", description="Add a track or link to a playlist")
@app_commands.describe(name="Playlist name", query="URL or search text")
async def playlist_add(interaction: discord.Interaction, name: str, query: str) -> None:
    if not await require_command_context(interaction):
        return
    await interaction.response.defer(thinking=True)
    try:
        tracks = await fetch_tracks(query, interaction.user.id)
    except Exception as exc:
        await interaction.followup.send(f"Failed to resolve that query: {exc}")
        return
    if not tracks:
        await interaction.followup.send("No results found for that query.")
        return
    payloads = [
        {
            "query": track.webpage_url,
            "title": track.title,
            "source": track.source,
            "thumbnail": track.thumbnail,
            "duration": coerce_duration(track.duration),
            "user_query": query,
        }
        for track in tracks
    ]
    added = await playlist_store.add_tracks(interaction.user.id, name, payloads)
    if not added:
        await interaction.followup.send("Playlist not found.")
        return
    if len(payloads) == 1:
        await interaction.followup.send(f"Added **{tracks[0].title}** to **{name}**.")
    else:
        await interaction.followup.send(f"Added {len(payloads)} tracks to **{name}**.")

@playlist_group.command(name="remove", description="Remove a track from a playlist")
@app_commands.describe(name="Playlist name", index="Track position (starting at 1)")
async def playlist_remove(interaction: discord.Interaction, name: str, index: int) -> None:
    if not await require_command_context(interaction):
        return
    removed = await playlist_store.remove_track(interaction.user.id, name, index - 1)
    if removed:
        await interaction.response.send_message(f"Removed **{removed['title']}** from **{name}**.")
    else:
        await interaction.response.send_message("Track not found in that playlist.")

@playlist_group.command(name="show", description="Show tracks inside a playlist")
@app_commands.describe(name="Playlist name")
async def playlist_show(interaction: discord.Interaction, name: str) -> None:
    if not await require_command_context(interaction):
        return
    playlist = await playlist_store.get_playlist(interaction.user.id, name)
    if playlist is None:
        await interaction.response.send_message("Playlist not found.")
        return
    if not playlist:
        await interaction.response.send_message("That playlist is empty.")
        return
    view = PlaylistPageView(interaction.user.id, name, playlist)
    embed = view.build_embed()
    await interaction.response.send_message(embed=embed, view=view)

@playlist_group.command(name="list", description="List all of your playlists")
async def playlist_list(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    playlists = await playlist_store.list_playlists(interaction.user.id)
    if not playlists:
        await interaction.response.send_message("You have no playlists yet.")
        return
    embed = discord.Embed(title=f"{interaction.user.display_name}'s Playlists", color=0xF8AA2A)
    for name, tracks in playlists.items():
        embed.add_field(name=name, value=f"{len(tracks)} tracks", inline=False)
    await interaction.response.send_message(embed=embed)

@playlist_group.command(name="play", description="Queue everything from one of your playlists")
@app_commands.describe(name="Playlist name")
async def playlist_play(interaction: discord.Interaction, name: str) -> None:
    if not await require_command_context(interaction):
        return
    playlist = await playlist_store.get_playlist(interaction.user.id, name)
    if not playlist:
        await interaction.response.send_message("Playlist not found or empty.")
        return
    await interaction.response.defer(thinking=True)
    player = get_player(interaction.guild)
    player.text_channel = interaction.channel  # type: ignore[assignment]
    if not await player.ensure_voice(interaction):
        return
    total = 0
    cached_tracks: list[Track] = []
    unresolved_entries = []
    for entry in playlist:
        query = entry.get("query")
        title = entry.get("title") or query or "Unknown track"
        duration = coerce_duration(entry.get("duration"))
        if isinstance(query, str) and query.startswith("http"):
            cached_tracks.append(
                Track(
                    title=title,
                    webpage_url=query,
                    stream_url=None,
                    duration=duration,
                    thumbnail=entry.get("thumbnail"),
                    uploader=entry.get("uploader"),
                    source=entry.get("source") or "playlist",
                    requester_id=interaction.user.id,
                )
            )
        else:
            unresolved_entries.append(entry)
    if cached_tracks:
        await player.enqueue_many(cached_tracks)
        total += len(cached_tracks)
    for entry in unresolved_entries:
        try:
            tracks = await fetch_tracks(entry.get("query", ""), interaction.user.id)
        except Exception as exc:
            await interaction.followup.send(f"Failed to load `{entry.get('title', 'Unknown')}`: {exc}")
            continue
        await player.enqueue_many(tracks)
        total += len(tracks)
    if total == 0:
        await interaction.followup.send("Nothing could be queued from that playlist.")
        return
    await interaction.followup.send(f"Queued {total} tracks from **{name}**.")
    await player.refresh_now_playing(force_new=True)
    await player.start_playback(interaction)

bot.tree.add_command(playlist_group)

@bot.tree.command(name="channel_access", description="Manage which channels are allowed to use the bot")
@app_commands.describe(action="add, remove, list, or clear the allowlist", channel="Channel to add or remove")
@app_commands.checks.has_permissions(manage_guild=True)
async def channel_access_command(
    interaction: discord.Interaction,
    action: Literal["add", "remove", "list", "clear"],
    channel: Optional[discord.TextChannel] = None,
) -> None:
    if not await require_guild(interaction):
        return
    guild = interaction.guild
    action = action.lower()
    if action == "list":
        allowed_ids = await allowed_channel_store.list_channels(guild.id)
        if not allowed_ids:
            await interaction.response.send_message("All channels are currently allowed.", ephemeral=True)
            return
        mentions = []
        for channel_id in allowed_ids:
            target = guild.get_channel(channel_id)
            mentions.append(target.mention if target else f"`#{channel_id}`")
        await interaction.response.send_message(
            "Allowed channels:\n" + "\n".join(mentions),
            ephemeral=True,
        )
        return
    if action == "clear":
        await allowed_channel_store.clear_channels(guild.id)
        await interaction.response.send_message(
            "Channel restrictions cleared. All channels can use the bot.",
            ephemeral=True,
        )
        return
    if channel is None:
        await interaction.response.send_message("Select a channel when using add/remove.", ephemeral=True)
        return
    if action == "add":
        added = await allowed_channel_store.add_channel(guild.id, channel.id)
        if added:
            message = f"{channel.mention} is now allowed."
        else:
            message = f"{channel.mention} was already allowed."
        await interaction.response.send_message(message, ephemeral=True)
        return
    if action == "remove":
        removed = await allowed_channel_store.remove_channel(guild.id, channel.id)
        if removed:
            message = f"{channel.mention} is no longer allowed."
        else:
            message = f"{channel.mention} was not on the allowlist."
        await interaction.response.send_message(message, ephemeral=True)
        return
    await interaction.response.send_message("Unsupported action.", ephemeral=True)

@bot.tree.command(name="help", description="List all bot commands")
async def help_command(interaction: discord.Interaction) -> None:
    if not await require_command_context(interaction):
        return
    embed = discord.Embed(title="Music Bot Commands", color=0x00B8D9)
    embed.description = "A modern music bot with queues, slash commands, playlists, and live controls."
    embed.add_field(
        name="Playback",
        value="`/play`, `/skip`, `/next`, `/previous`, `/pause`, `/resume`, `/stop`, `/volume`, `/repeat`, `/cp`",
        inline=False,
    )
    embed.add_field(name="Queue", value="`/queue`, `/shuffle`", inline=False)
    embed.add_field(name="Playlists", value="`/playlist create|delete|add|remove|show|list|play`", inline=False)
    embed.add_field(name="Discovery", value="`/search <query>`", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)

def main() -> None:
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Set the DISCORD_TOKEN environment variable or add it to a .env file")
    bot.run(token)

if __name__ == "__main__":
    main()
