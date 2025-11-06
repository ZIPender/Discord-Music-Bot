from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import random
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import discord
from discord.abc import Messageable
import yt_dlp
from yt_dlp.utils import DownloadError, std_headers

logger = logging.getLogger(__name__)


DEFAULT_HEADERS = dict(std_headers)
DEFAULT_HEADERS.setdefault("Accept-Language", os.getenv("YTDL_ACCEPT_LANGUAGE", "en-US,en;q=0.9"))

YTDL_BASE_OPTIONS: Dict[str, Any] = {
    "format": "bestaudio/best",
    "noplaylist": False,
    "quiet": True,
    "default_search": "auto",
    "extract_flat": "in_playlist",
    "source_address": os.getenv("YTDL_SOURCE_ADDRESS", "0.0.0.0"),
    "http_headers": DEFAULT_HEADERS,
}

STREAM_YTDL_BASE_OPTIONS: Dict[str, Any] = {**YTDL_BASE_OPTIONS, "extract_flat": False}

YTDL_BLOCKING_HINTS: Tuple[str, ...] = (
    "sign in to confirm you're not a bot",
    "press and hold",
    "confirm you’re not a bot",
    "confirm you're not a bot",
    "http error 429",
)

YTDL_CLIENT_SEQUENCE: Tuple[str, ...] = tuple(
    client.strip().lower()
    for client in os.getenv("YTDL_CLIENT_SEQUENCE", "android,ios,default").split(",")
    if client.strip()
)

_YTDL_INSTANCE_CACHE: Dict[Tuple[str, bool], yt_dlp.YoutubeDL] = {}
# Public Piped instances occasionally rotate domains. Allow overrides.
PIPED_BASE_URLS: Tuple[str, ...] = tuple(
    host.strip().rstrip("/")
    for host in os.getenv("PIPED_BASE_URLS", "https://piped.mha.fi,https://piped.video").split(",")
    if host.strip()
)
PIPED_HTTP_TIMEOUT = float(os.getenv("PIPED_HTTP_TIMEOUT", "8.0"))
ENABLE_PIPED_FALLBACK = os.getenv("ENABLE_PIPED_FALLBACK", "1") not in {"0", "false", "False"}
PIPED_USER_AGENT = os.getenv("PIPED_USER_AGENT", "DiscordMusicBot/1.0 (+github.com/discordMusicBot)")


def _android_headers() -> Dict[str, str]:
    version = os.getenv("YTDL_ANDROID_CLIENT_VERSION", "19.25.34")
    headers = dict(std_headers)
    headers.update(
        {
            "User-Agent": os.getenv(
                "YTDL_ANDROID_USER_AGENT",
                f"com.google.android.youtube/{version} (Linux; U; Android 13) gzip",
            ),
            "X-YouTube-Client-Name": "3",
            "X-YouTube-Client-Version": version,
            "Accept-Language": os.getenv("YTDL_ACCEPT_LANGUAGE", "en-US,en;q=0.9"),
        }
    )
    return headers


def _ios_headers() -> Dict[str, str]:
    version = os.getenv("YTDL_IOS_CLIENT_VERSION", "19.23.3")
    headers = dict(std_headers)
    headers.update(
        {
            "User-Agent": os.getenv(
                "YTDL_IOS_USER_AGENT",
                f"com.google.ios.youtube/{version} (iPhone14,2; iOS 17.5.1; gzip)",
            ),
            "X-YouTube-Client-Name": "5",
            "X-YouTube-Client-Version": version,
            "Accept-Language": os.getenv("YTDL_ACCEPT_LANGUAGE", "en-US,en;q=0.9"),
        }
    )
    return headers


def _apply_client_profile(options: Dict[str, Any], client: str) -> Dict[str, Any]:
    # Return a fresh copy with client-specific overrides to avoid mutating base options.
    customized = copy.deepcopy(options)
    youtube_args = customized.setdefault("extractor_args", {}).setdefault("youtube", {})

    if client == "android":
        customized["http_headers"] = _android_headers()
        youtube_args["player_client"] = ["android"]
    elif client == "ios":
        customized["http_headers"] = _ios_headers()
        youtube_args["player_client"] = ["ios"]
    elif client == "default":
        # No additional overrides; fall back to original desktop headers.
        pass
    else:
        logger.debug("Unknown yt-dlp client override '%s'; using default options.", client)
    return customized


def _get_ytdl(client: str, *, stream: bool) -> yt_dlp.YoutubeDL:
    key = (client, stream)
    if key not in _YTDL_INSTANCE_CACHE:
        base_options = STREAM_YTDL_BASE_OPTIONS if stream else YTDL_BASE_OPTIONS
        effective_client = client or "default"
        customized = _apply_client_profile(base_options, effective_client)
        _YTDL_INSTANCE_CACHE[key] = yt_dlp.YoutubeDL(customized)
    return _YTDL_INSTANCE_CACHE[key]


def _iter_clients() -> Iterable[str]:
    if not YTDL_CLIENT_SEQUENCE:
        yield "android"
        yield "default"
        return
    yield from YTDL_CLIENT_SEQUENCE


def _extract_with_fallback(identifier: str, *, stream: bool) -> Any:
    last_error: Optional[Exception] = None
    for client in _iter_clients():
        ydl = _get_ytdl(client, stream=stream)
        try:
            return ydl.extract_info(identifier, download=False)
        except DownloadError as exc:
            error_text = str(exc).lower()
            if any(marker in error_text for marker in YTDL_BLOCKING_HINTS):
                logger.warning(
                    "yt-dlp client '%s' blocked by YouTube (%s). Trying next client.", client, error_text
                )
                last_error = exc
                continue
            raise
        except Exception as exc:  # pragma: no cover - unexpected extractor failure
            last_error = exc
            logger.warning("yt-dlp client '%s' failed unexpectedly: %s", client, exc)
            continue
    if last_error:
        raise last_error
    raise RuntimeError("yt-dlp extraction failed with no available clients.")


def _is_block_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in YTDL_BLOCKING_HINTS)


def _piped_request(path: str, params: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    if not ENABLE_PIPED_FALLBACK or not PIPED_BASE_URLS:
        return None
    params = params or {}
    query = urllib.parse.urlencode(params)
    for base in PIPED_BASE_URLS:
        url = f"{base}{path}"
        if query:
            url = f"{url}?{query}"
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "Accept-Language": DEFAULT_HEADERS.get("Accept-Language", "en-US,en;q=0.9"),
                "User-Agent": PIPED_USER_AGENT,
                "Referer": base,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=PIPED_HTTP_TIMEOUT) as response:
                if response.status != 200:
                    continue
                payload = response.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.debug("Piped request to %s failed: %s", base, exc)
            continue
        try:
            return json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError as exc:
            logger.debug("Invalid JSON from %s: %s", url, exc)
            continue
    return None


YOUTUBE_VIDEO_ID_PATTERN = re.compile(
    r"(?:v=|\/)([0-9A-Za-z_-]{11})(?:\?|&|$)",
    re.IGNORECASE,
)


def _extract_video_id(query: str) -> Optional[str]:
    if len(query) == 11 and re.match(r"^[0-9A-Za-z_-]{11}$", query):
        return query
    match = YOUTUBE_VIDEO_ID_PATTERN.search(query)
    if match:
        return match.group(1)
    return None


YOUTUBE_PLAYLIST_ID_PATTERN = re.compile(
    r"(?:list=)([0-9A-Za-z_-]{10,})",
    re.IGNORECASE,
)


def _extract_playlist_id(query: str) -> Optional[str]:
    match = YOUTUBE_PLAYLIST_ID_PATTERN.search(query)
    if match:
        return match.group(1)
    return None


def _piped_audio_stream_url(data: Dict[str, Any]) -> Optional[str]:
    streams = data.get("audioStreams") or []
    if not isinstance(streams, list):
        return None
    best = None
    best_bitrate = -1
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        url = stream.get("url")
        bitrate = stream.get("bitrate") or 0
        if url and isinstance(url, str) and bitrate > best_bitrate:
            best = url
            best_bitrate = bitrate
    return best


def _piped_track_from_watch(data: Dict[str, Any], requester_id: int) -> Optional[Track]:
    stream_url = _piped_audio_stream_url(data)
    if not stream_url:
        return None
    video_id = data.get("id")
    webpage_url = data.get("url") or data.get("playerUrl")
    if not webpage_url and video_id:
        webpage_url = f"https://www.youtube.com/watch?v={video_id}"
    title = data.get("title") or "Unknown title"
    duration = coerce_duration(data.get("duration"))
    thumbnail = data.get("thumbnailUrl") or data.get("thumbnail")
    uploader = data.get("uploader")
    return Track(
        title=title,
        webpage_url=webpage_url or stream_url,
        stream_url=stream_url,
        duration=duration,
        thumbnail=thumbnail,
        uploader=uploader,
        source="YouTube (piped)",
        requester_id=requester_id,
    )


def _piped_fetch_video(video_id: str, requester_id: int) -> Optional[Track]:
    payload = _piped_request("/api/v1/watch", {"v": video_id})
    if not payload:
        return None
    if payload.get("error"):
        logger.debug("Piped watch error for %s: %s", video_id, payload.get("error"))
        return None
    payload.setdefault("id", video_id)
    if "url" not in payload:
        payload["url"] = f"https://www.youtube.com/watch?v={video_id}"
    return _piped_track_from_watch(payload, requester_id)


def _piped_fetch_playlist(playlist_id: str, requester_id: int) -> List[Track]:
    playlist_payload = _piped_request(f"/api/v1/playlists/{playlist_id}")
    if not playlist_payload:
        return []
    related = playlist_payload.get("relatedStreams") or []
    tracks: List[Track] = []
    for item in related:
        if not isinstance(item, dict):
            continue
        video_id = _extract_video_id(item.get("url") or "")
        if not video_id:
            continue
        track = _piped_fetch_video(video_id, requester_id)
        if track:
            tracks.append(track)
    return tracks


def _piped_search(query: str, requester_id: int) -> Optional[Track]:
    search_payload = _piped_request("/api/v1/search", {"q": query, "filter": "videos"})
    if not search_payload or not isinstance(search_payload, list):
        return None
    for item in search_payload:
        if not isinstance(item, dict):
            continue
        video_id = item.get("url")
        video_id = _extract_video_id(video_id or "")
        if not video_id:
            continue
        return _piped_fetch_video(video_id, requester_id)
    return None


def _fetch_tracks_via_piped(query: str, requester_id: int) -> List[Track]:
    video_id = _extract_video_id(query)
    playlist_id = _extract_playlist_id(query)
    if playlist_id:
        playlist_tracks = _piped_fetch_playlist(playlist_id, requester_id)
        if playlist_tracks:
            return playlist_tracks
    if video_id:
        track = _piped_fetch_video(video_id, requester_id)
        return [track] if track else []
    track = _piped_search(query, requester_id)
    return [track] if track else []


def _resolve_stream_via_piped(track: Track) -> Optional[str]:
    video_id = _extract_video_id(track.webpage_url)
    if not video_id:
        return None
    refreshed = _piped_fetch_video(video_id, track.requester_id)
    if refreshed and refreshed.stream_url:
        # Update track metadata to keep it fresh for embeds.
        track.stream_url = refreshed.stream_url
        track.title = refreshed.title
        track.thumbnail = refreshed.thumbnail
        track.duration = refreshed.duration
        track.uploader = refreshed.uploader
        track.source = refreshed.source
        return refreshed.stream_url
    return None


FFMPEG_BEFORE_OPTS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTS = "-vn"


def coerce_duration(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return max(number, 0)


class RepeatMode(str, Enum):
    NONE = "none"
    ONE = "one"
    ALL = "all"


@dataclass
class Track:
    title: str
    webpage_url: str
    stream_url: Optional[str]
    duration: Optional[int]
    thumbnail: Optional[str]
    uploader: Optional[str]
    source: str
    requester_id: int

    def clone(self) -> "Track":
        return Track(
            title=self.title,
            webpage_url=self.webpage_url,
            stream_url=self.stream_url,
            duration=self.duration,
            thumbnail=self.thumbnail,
            uploader=self.uploader,
            source=self.source,
            requester_id=self.requester_id,
        )

    def create_audio(self, *, volume: float = 0.6) -> discord.PCMVolumeTransformer:
        if not self.stream_url:
            raise RuntimeError("Track stream URL is not resolved.")
        audio = discord.FFmpegPCMAudio(
            self.stream_url,
            before_options=FFMPEG_BEFORE_OPTS,
            options=FFMPEG_OPTS,
        )
        return discord.PCMVolumeTransformer(audio, volume)


async def fetch_tracks(query: str, requester_id: int) -> List[Track]:
    loop = asyncio.get_event_loop()

    def _extract() -> List[Track]:
        try:
            data = _extract_with_fallback(query, stream=False)
        except Exception as exc:
            if _is_block_error(exc):
                piped_tracks = _fetch_tracks_via_piped(query, requester_id)
                if piped_tracks:
                    logger.info("Using Piped fallback for query '%s' with %d tracks.", query, len(piped_tracks))
                    return piped_tracks
            raise
        entries = data.get("entries") if isinstance(data, dict) and data.get("entries") else [data]
        tracks: List[Track] = []
        for entry in entries:
            if entry is None:
                continue
            raw_url = entry.get("url")
            webpage_url = entry.get("webpage_url") or entry.get("original_url")
            if not webpage_url:
                if raw_url and raw_url.startswith("http"):
                    webpage_url = raw_url
                elif entry.get("extractor_key") == "Youtube" and raw_url:
                    webpage_url = f"https://www.youtube.com/watch?v={raw_url}"
                else:
                    webpage_url = raw_url or query
            stream_url = None
            if raw_url and raw_url.startswith("http") and entry.get("_type") != "url":
                stream_url = raw_url
            title = entry.get("title") or "Unknown title"
            duration = coerce_duration(entry.get("duration"))
            thumbnail = entry.get("thumbnail")
            uploader = entry.get("uploader")
            extractor = entry.get("extractor_key") or "Unknown"
            tracks.append(
                Track(
                    title=title,
                    webpage_url=webpage_url,
                    stream_url=stream_url,
                    duration=duration,
                    thumbnail=thumbnail,
                    uploader=uploader,
                    source=extractor,
                    requester_id=requester_id,
                )
            )
        return tracks

    return await loop.run_in_executor(None, _extract)


async def resolve_stream_url(track: Track) -> Optional[str]:
    loop = asyncio.get_running_loop()

    def _extract() -> Optional[str]:
        try:
            data = _extract_with_fallback(track.webpage_url, stream=True)
        except Exception as exc:
            if _is_block_error(exc):
                stream = _resolve_stream_via_piped(track)
                if stream:
                    logger.info("Resolved stream via Piped for %s.", track.webpage_url)
                    return stream
            raise
        if isinstance(data, dict) and data.get("entries"):
            first = data["entries"][0]
        else:
            first = data
        if not isinstance(first, dict):
            return None
        url = first.get("url")
        if not url or not url.startswith("http"):
            return None
        # update cached metadata when available
        track.duration = track.duration or coerce_duration(first.get("duration"))
        track.thumbnail = track.thumbnail or first.get("thumbnail")
        track.uploader = track.uploader or first.get("uploader")
        return url

    try:
        return await loop.run_in_executor(None, _extract)
    except Exception:
        return None


class PlayerControls(discord.ui.View):
    def __init__(self, player: "MusicPlayer") -> None:
        super().__init__(timeout=180)
        self.player = player

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        voice_state = interaction.user.voice
        if not voice_state or not voice_state.channel:
            await interaction.response.send_message(
                "You need to be connected to a voice channel to use the controls.", ephemeral=True
            )
            return False
        if self.player.voice and voice_state.channel != self.player.voice.channel:
            await interaction.response.send_message(
                "You must be in the same voice channel as the bot to use the controls.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(emoji="⏮️", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.player.play_previous(interaction, ephemeral=True)

    @discord.ui.button(emoji="⏯️", style=discord.ButtonStyle.primary)
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        voice = self.player.voice
        if not voice:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        if voice.is_paused():
            voice.resume()
            await interaction.response.send_message("Resumed playback.", ephemeral=True)
        elif voice.is_playing():
            voice.pause()
            await interaction.response.send_message("Paused playback.", ephemeral=True)
        else:
            await interaction.response.send_message("Nothing to pause/resume.", ephemeral=True)

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.primary)
    async def skip(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.player.skip(interaction, ephemeral=True)

    @discord.ui.button(emoji="🔀", style=discord.ButtonStyle.success)
    async def shuffle(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        random.shuffle(self.player.queue)
        await _respond(interaction, "Queue shuffled.", ephemeral=True)

    @discord.ui.button(emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.player.stop(interaction, ephemeral=True)

    @discord.ui.button(emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def volume_down(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        new_volume = await self.player.adjust_volume(-0.1)
        await interaction.response.send_message(f"Volume set to {int(new_volume * 100)}%.", ephemeral=True)
        await self.player.refresh_now_playing()

    @discord.ui.button(emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def volume_up(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        new_volume = await self.player.adjust_volume(0.1)
        await interaction.response.send_message(f"Volume set to {int(new_volume * 100)}%.", ephemeral=True)
        await self.player.refresh_now_playing()


class MusicPlayer:
    def __init__(self, bot: discord.Client, guild: discord.Guild) -> None:
        self.bot = bot
        self.guild = guild
        self.queue: List[Track] = []
        self.history: List[Track] = []
        self.current: Optional[Track] = None
        self.repeat_mode: RepeatMode = RepeatMode.NONE
        self.volume: float = 0.6
        self.text_channel: Optional[Messageable] = None
        self.controls_view: Optional[PlayerControls] = None
        self.control_message: Optional[discord.Message] = None
        self._lock = asyncio.Lock()

    @property
    def voice(self) -> Optional[discord.VoiceClient]:
        return self.guild.voice_client

    async def enqueue(self, track: Track, *, at_front: bool = False) -> None:
        async with self._lock:
            if at_front:
                self.queue.insert(0, track)
            else:
                self.queue.append(track)

    async def enqueue_many(self, tracks: Sequence[Track]) -> None:
        if not tracks:
            return
        async with self._lock:
            self.queue.extend(tracks)

    async def ensure_voice(
        self, target: discord.Interaction | discord.ApplicationContext | discord.ext.commands.Context
    ) -> bool:
        guild = getattr(target, "guild", None)
        if guild is None:
            await _respond(target, "This command can only be used in a server.")
            return False
        if not isinstance(target, discord.Interaction):
            member = getattr(target, "author", None)
        else:
            member = target.user
        voice_state = getattr(member, "voice", None)
        if voice_state and voice_state.channel:
            try:
                if not self.voice or not self.voice.is_connected():
                    await voice_state.channel.connect()
                elif self.voice.channel != voice_state.channel:
                    await self.voice.move_to(voice_state.channel)
            except RuntimeError:
                await _respond(
                    target,
                    "Voice support is missing required dependencies. Install PyNaCl or run `pip install PyNaCl` on the host.",
                )
                return False
            return True
        await _respond(target, "You must be connected to a voice channel first.")
        return False

    async def start_playback(self, target) -> None:
        if not await self.ensure_voice(target):
            return
        voice = self.voice
        if voice and voice.is_playing():
            return
        if not self.current and self.queue:
            await self._play_next()

    async def _play_next(self) -> None:
        async with self._lock:
            if not self.queue:
                self.current = None
                await self._maybe_cleanup_message()
                return
            track = self.queue.pop(0)
            if self.current:
                self.history.append(self.current)
                self.history = self.history[-25:]
            self.current = track
        await self._start_track(track)

    async def refresh_now_playing(self, *, force_new: bool = False) -> None:
        if not self.current:
            return
        await self._send_now_playing(self.current, force_new=force_new)

    async def _start_track(self, track: Track) -> None:
        voice = self.voice
        if not voice:
            return

        if not track.stream_url:
            stream_url = await resolve_stream_url(track)
            if not stream_url:
                if self.text_channel:
                    await self.text_channel.send(f"Unable to load **{track.title}**; skipping.")
                await self._play_next()
                return
            track.stream_url = stream_url

        def after_playback(error: Optional[Exception]) -> None:
            if error and self.text_channel:
                self.bot.loop.create_task(self.text_channel.send(f"Playback error: {error}"))
            self.bot.loop.create_task(self._handle_after())

        try:
            audio = track.create_audio(volume=self.volume)
        except discord.ClientException as exc:
            if self.text_channel:
                if "ffmpeg" in str(exc).lower():
                    await self.text_channel.send(
                        "FFmpeg executable was not found. Install FFmpeg and make sure it is available in PATH."
                    )
                else:
                    await self.text_channel.send(f"Unable to start playback: {exc}")
            return

        try:
            voice.play(audio, after=after_playback)
        except discord.ClientException as exc:
            if self.text_channel:
                await self.text_channel.send(f"Already playing audio ({exc}).")
            return
        await self._send_now_playing(track)

    async def _handle_after(self) -> None:
        if self.repeat_mode == RepeatMode.ONE and self.current:
            await self.enqueue(self.current.clone(), at_front=True)
        elif self.repeat_mode == RepeatMode.ALL and self.current:
            await self.enqueue(self.current.clone())
        await self._play_next()

    async def skip(self, interaction_or_ctx, *, ephemeral: bool = False) -> None:
        voice = self.voice
        if not voice or not voice.is_playing():
            await _respond(interaction_or_ctx, "Nothing to skip.", ephemeral=ephemeral)
            return
        voice.stop()
        await _respond(interaction_or_ctx, "Skipped.", ephemeral=ephemeral)

    async def stop(self, interaction_or_ctx, *, ephemeral: bool = False) -> None:
        voice = self.voice
        if voice:
            voice.stop()
            await voice.disconnect(force=True)
        async with self._lock:
            self.queue.clear()
            self.current = None
        await self._maybe_cleanup_message()
        await _respond(interaction_or_ctx, "Stopped playback and cleared the queue.", ephemeral=ephemeral)

    async def play_previous(self, interaction_or_ctx, *, ephemeral: bool = False) -> None:
        if not self.history:
            await _respond(interaction_or_ctx, "No previous track available.", ephemeral=ephemeral)
            return
        last = self.history.pop()
        if self.current:
            await self.enqueue(self.current.clone(), at_front=True)
        self.current = None
        await self.enqueue(last.clone(), at_front=True)
        if self.voice and self.voice.is_playing():
            self.voice.stop()
        await _respond(interaction_or_ctx, f"Replaying **{last.title}**.", ephemeral=ephemeral)

    async def shuffle(self) -> None:
        async with self._lock:
            random.shuffle(self.queue)

    async def set_repeat_mode(self, mode: RepeatMode) -> RepeatMode:
        self.repeat_mode = mode
        return mode

    async def set_volume(self, volume: float) -> float:
        self.volume = max(0.0, min(volume, 2.0))
        voice = self.voice
        if voice and voice.source and isinstance(voice.source, discord.PCMVolumeTransformer):
            voice.source.volume = self.volume
        return self.volume

    async def adjust_volume(self, delta: float) -> float:
        return await self.set_volume(self.volume + delta)

    async def _send_now_playing(self, track: Track, *, force_new: bool = False) -> None:
        channel = self.text_channel
        if channel is None:
            return
        embed = discord.Embed(title="Now Playing", description=f"[{track.title}]({track.webpage_url})", color=0x55acee)
        embed.add_field(name="Source", value=track.source, inline=True)
        duration = coerce_duration(track.duration)
        if duration:
            minutes, seconds = divmod(duration, 60)
            embed.add_field(name="Duration", value=f"{minutes}:{seconds:02d}", inline=True)
        embed.add_field(name="Requested by", value=f"<@{track.requester_id}>", inline=True)
        embed.add_field(name="Volume", value=f"{int(self.volume * 100)}%", inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(text=f"Repeat: {self.repeat_mode.value} | Queue: {len(self.queue)} tracks")

        self.controls_view = PlayerControls(self)
        if force_new and self.control_message:
            try:
                await self.control_message.delete()
            except discord.HTTPException:
                pass
            self.control_message = None
        if self.control_message:
            try:
                await self.control_message.edit(embed=embed, view=self.controls_view)
                return
            except discord.NotFound:
                self.control_message = None
        self.control_message = await channel.send(embed=embed, view=self.controls_view)

    async def _maybe_cleanup_message(self) -> None:
        if self.control_message:
            try:
                await self.control_message.edit(content="Queue finished.", embed=None, view=None)
            except discord.HTTPException:
                pass
            self.control_message = None

    def formatted_queue(self) -> List[str]:
        formatted = []
        for idx, track in enumerate(self.queue, start=1):
            minutes = seconds = 0
            duration = coerce_duration(track.duration)
            if duration:
                minutes, seconds = divmod(duration, 60)
            duration_text = f"{minutes}:{seconds:02d}" if duration else "live"
            formatted.append(f"{idx}. {track.title} ({duration_text})")
        return formatted


async def _respond(target, message: str, *, ephemeral: bool = False) -> None:
    if isinstance(target, discord.Interaction):
        if target.response.is_done():
            await target.followup.send(message, ephemeral=ephemeral)
        else:
            await target.response.send_message(message, ephemeral=ephemeral)
    else:
        await target.send(message)
