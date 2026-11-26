"""Radio: a station that plays *any* song, with timed lyrics that follow it.

    !radio <song or link>     resolve, join your channel and play it
    !radio play <...>         the same, spelled out — playlists included
    !radio queue [song]       show the queue, or add to it
    !radio skip / previous    move through the queue
    !radio pause / resume     hold the music, then let it go
    !radio loop / shuffle     repeat, or play the queue out of order
    !radio autoplay           keep going when the queue runs dry — 24/7
    !radio karaoke            suppress the vocals and push the instrumental up
    !radio filter <name>      bass boost, clarity and other EQ presets
    !radio setvc [#channel]   park the station in a voice channel for good
    !radio volume <0-200>     set the output level
    !radio remove <n>         drop one entry from the queue
    !radio clear              empty the queue
    !radio now                repost the now-playing card
    !radio lyrics             post the live, timed-lyrics card
    !radio search <song>      numbered results — reply with the number to queue one
    !radio 24/7               stay on air forever, playing Juice WRLD
    !radiointerface [#chan]   one card, one channel: type a name or drop a file
    !radio stop               clear everything and leave the channel
    !dj @role                 only that role may drive the station (off = anyone)

Unlike the mixtape station — ``,slimefm``, in ``cogs/radio.py`` — which shuffles
a fixed folder, this one takes anything the web can serve: a SoundCloud or
YouTube link, a Spotify link, or a plain song name.

**Where a song comes from.** Playback runs through a Lavalink node (see
``utils/core/lavalink.py``), which searches, streams and mixes for the bot. A
name is looked up on YouTube Music and then on SoundCloud; a link is loaded
exactly as pasted. Nothing is downloaded first, so a track starts as soon as it
is found and no song ever dies mid-playback on an expiring CDN link. A link the
node cannot load — a Spotify track on a node without the LavaSrc plugin, say —
falls back to the song name behind it and is searched for instead.

**Playlists.** Pasting a Spotify playlist or album, a YouTube playlist or a
SoundCloud set queues the whole thing (up to ``PLAYLIST_LIMIT`` tracks): the
node returns the collection in one call and each entry streams only when it
comes up. A Spotify collection the node cannot read is read from its public
embed page instead, and its tracks are found by name as they reach the front of
the queue.

**Karaoke** (``!radio karaoke``) switches the node's karaoke filter on, which
notches out the centre band a lead vocal usually sits in and lifts what is left.
Because the node reshapes the stream it is already playing, it takes effect
immediately and nobody loses their place.

**Filters** (``!radio filter``) put one EQ preset in front of the music — bass
boost, deep bass, clarity, vocal-forward, club and loud — as the node's fifteen
band equalizer, so it stacks with karaoke and with the volume, and switching one
is heard on the track that is already playing.

**Autoplay** never runs dry. When the queue empties it looks for more from the
same artist, then widens to a YouTube search for a mix around them, and only
gives up with something to say when even that finds nothing. With autoplay on
the next track is picked ahead of time, so the station rolls on continuously —
and ``!radio setvc #channel`` parks it in a voice channel 24/7, re-joining on
every start the way ``,setradiovc`` does for the mixtapes.

The card follows the now-playing card people are used to — cover, title, length,
who asked, and which song it took over from — and the lyrics card mirrors the
current line in bold as the song runs, the way the reference screenshots show.
When one song takes over from the last, the card is retired and posted again
underneath the new song, so the controls always sit with the music they belong
to; the lyric card goes with it and lyrics start switched off until the button
is pressed again. Stepping back and forward walks the songs the station has
already played in both directions, rather than picking something new on the way
forward.

**Picking from a list.** ``!radio search`` posts numbered results and
remembers them for that person in that channel; the next message they send as a
bare number queues that track, exactly as if they had typed the request out.
The pending pick is keyed by ``(channel, user)`` and expires, the same way the
AI cog's "reply with the number" choices work.

**Who may drive it.** ``!dj @role`` names the role that may play songs, skip,
pause, change the volume or touch autoplay, shuffle and karaoke; until one is
set, whoever started the station (or anybody in its voice channel) can work the
controls, and server managers and the bot's own staff always can. The card's
buttons ask for the same permission as the commands.

**The interface channel.** ``!radiointerface #channel`` turns a channel into the
station's own little interface: the bot keeps exactly one card in it, and
deletes everything anybody else posts. Typing a song name or a link in there
plays it, dropping a file in there queues it — an MP4 is played for its audio
and its picture ignored — and the card carries the
transport, a search button that opens a proper picker, a volume control and a
switch that hands the voice channel over to the Juice WRLD radio and back.
Because the card is the channel, it is edited in place rather than reposted on
every song. The anti-MP3 filter leaves that channel alone for the same reason.

**24/7.** ``!radio 24/7`` keeps the station on air for good and plays Juice
WRLD: every autoplay pick is a title from the bot's own Juice WRLD library,
looked up on the node, and no title repeats until the whole library has been
through. ``!radio setvc`` parks the station in a voice channel on the same
terms, so a restart walks straight back into it.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from pathlib import Path
from typing import Any

import aiohttp
import discord
import wavelink
from discord.ext import commands, tasks

from config import EMBED_COLOR, EMBED_COLORS, PREFIX
from utils.core import eras, lavalink, radio
from utils.core.views import SimpleLayout, usage_card

logger = logging.getLogger("slimey.station")

#: How many tracks "previous" can walk back through.
HISTORY_LIMIT = 25
#: How often the lyric card checks whether the highlighted line moved.
LYRIC_TICK = 1.5
#: How many lines of a synced lyric sheet the card shows around the current one.
LYRIC_WINDOW = 9
#: How many tracks autoplay keeps in the queue, so the 24/7 station rolls on
#: without a gap between songs.
PREFETCH_AHEAD = 4
#: How long to wait before Lavalink is asked about a node that would not load.
NODE_RETRY_HINT = "The Lavalink node isn't connected — try again in a moment."
#: How many results `!radio search` offers to pick from.
SEARCH_LIMIT = 10
#: How long a posted search waits for its number, matching the AI cog's
#: ``CHOICE_TTL_SECONDS``. After this the pick is dropped rather than a stray
#: number in chat queuing something from a stale list.
SEARCH_PICK_TTL = 180.0
#: A bare number, optionally ``#12.`` or ``7)`` — the same shape the AI cog's
#: pending choices accept.
_PICK_RE = re.compile(r"#?(\d{1,2})[.)]?\Z")

#: A title that advertises an alternate recording — a sped-up or nightcore
#: edit, a slowed remix, a cover, a loop. Autoplay only ever wants the plain
#: record: a sped-up upload is a different video and plays back fast, which
#: sounds like the station itself is running at the wrong speed.
_VARIANT_RE = re.compile(
    r"\b(?:sped|speed\s*up|nightcore|slowed|reverb|chopped|screwed|8d|"
    r"instrumental|karaoke|remix|mashup|extended|remaster(?:ed)?)\b",
    re.IGNORECASE,
)


def _is_variant(title: str) -> bool:
    """Whether a title says it is an alternate recording rather than the song."""
    return bool(_VARIANT_RE.search(title or ""))

#: Where a parked station's voice channel is remembered, and where the DJ role
#: is kept. Both match the constants in ``utils.core.settings``; they are spelled
#: out here on purpose, since importing a name a reloaded process's older
#: settings module may not have would take the whole cog down.
STATION_VOICE_KEY = "station_voice"
LEGACY_STATION_VOICE_KEY = "wipradio_voice"
DJ_ROLE_KEY = "dj_role"
#: The interface channel, and the one card that is the station inside it.
INTERFACE_KEY = "station_interface"
INTERFACE_MESSAGE_KEY = "station_interface_message"

#: What the interface channel queues as an upload. Video files are accepted
#: too: the node opens the container and plays the audio track inside it, so an
#: MP4 dropped in here is heard, never shown.
AUDIO_EXTS = frozenset({".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac"})
VIDEO_EXTS = frozenset({".mp4", ".m4v", ".mov", ".webm", ".mkv"})
MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS
#: How far each press of the volume button moves the station, in percent.
VOLUME_STEP = 10
#: How long a voice handshake may take before a switch is called off.
VOICE_TIMEOUT = 25
#: How long the first pick after a switch may take before the station stays idle.
SWITCH_PLAY_TIMEOUT = 45
#: How often the station checks that its Lavalink session is actually alive.
#: wavelink can leave a node looking connected long after its socket died, and
#: nothing else notices until someone asks it to play.
NODE_HEALTH_INTERVAL = 25
#: How long a passing note in a station channel stays up, in seconds.
NOTE_LIFETIME = 8
#: How long anything other than a card may sit in the interface channel before
#: it is tidied away: command replies, search lists, confirmations, loading
#: cards. The channel is the station's interface, so it holds one card only.
INTERFACE_MESSAGE_LIFETIME = 90
#: How long a "looking…" or "queued" card stays up, in seconds.
LOADING_LIFETIME = 15


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def stored_id(settings: Any, key: str, guild_id: int, *, accessor: str) -> int | None:
    """Read an id the dashboard stores, or ``None`` when it was never set.

    ``DashboardSettings`` grows a dedicated accessor for each new setting, but a
    cog reload does not re-import that module: reloading ``cogs.station`` into a
    process started before the accessor existed would otherwise fail with an
    ``AttributeError``. The generic store the accessor is built on has been
    there all along, so that is the fallback.
    """
    if settings is None:
        return None
    getter = getattr(settings, accessor, None)
    if callable(getter):
        return getter(int(guild_id))
    reader = getattr(settings, "stored", None)
    if not callable(reader):
        return None
    value = reader(key, guild_id=int(guild_id))
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


async def store_id(
    settings: Any, key: str, guild_id: int, value: int | None, *, setter: str
) -> None:
    """Remember (or clear) an id, preferring the dedicated accessor."""
    if settings is None:
        return
    write = getattr(settings, setter, None)
    if callable(write):
        await write(int(guild_id), value)
        return
    writer = getattr(settings, "set_value", None)
    if not callable(writer):
        logger.warning("DashboardSettings cannot store %s", key)
        return
    await writer(key, value, guild_id=int(guild_id))


def parked_voice_id(settings: Any, guild_id: int) -> int | None:
    """The voice channel a 24/7 station was parked in, or ``None``.

    The key this lived under before the cog was called something else is read
    too, so a station parked by that build is still found on the next start;
    new parks are written under the current key only.
    """
    found = stored_id(settings, STATION_VOICE_KEY, guild_id, accessor="station_voice_id")
    if found is not None:
        return found
    reader = getattr(settings, "stored", None)
    if not callable(reader):
        return None
    try:
        legacy = reader(LEGACY_STATION_VOICE_KEY, guild_id=int(guild_id))
        return int(legacy) if legacy else None
    except (TypeError, ValueError):
        return None


async def store_parked_voice(
    settings: Any, guild_id: int, channel_id: int | None
) -> None:
    """Remember (or forget) the channel a 24/7 station is parked in."""
    await store_id(
        settings, STATION_VOICE_KEY, guild_id, channel_id, setter="set_station_voice"
    )


def dj_role_id_for(settings: Any, guild_id: int) -> int | None:
    """The role allowed to drive the station, or ``None`` if everyone may."""
    return stored_id(settings, DJ_ROLE_KEY, guild_id, accessor="dj_role_id")


async def store_dj_role(settings: Any, guild_id: int, role_id: int | None) -> None:
    """Set (or clear) the role allowed to drive the station."""
    await store_id(settings, DJ_ROLE_KEY, guild_id, role_id, setter="set_dj_role")


def interface_channel_id(settings: Any, guild_id: int) -> int | None:
    """The channel used as the station's interface, or ``None`` when unset."""
    return stored_id(settings, INTERFACE_KEY, guild_id, accessor="station_interface_id")


async def store_interface_channel(
    settings: Any, guild_id: int, channel_id: int | None
) -> None:
    """Remember (or forget) the station's interface channel."""
    await store_id(
        settings, INTERFACE_KEY, guild_id, channel_id, setter="set_station_interface"
    )


def interface_message_id(settings: Any, guild_id: int) -> int | None:
    """The id of the card living in the interface channel, if one is known."""
    return stored_id(
        settings, INTERFACE_MESSAGE_KEY, guild_id, accessor="station_interface_message_id"
    )


async def store_interface_message(
    settings: Any, guild_id: int, message_id: int | None
) -> None:
    """Remember which message in the interface channel is the card."""
    await store_id(
        settings,
        INTERFACE_MESSAGE_KEY,
        guild_id,
        message_id,
        setter="set_station_interface_message",
    )


def divider() -> discord.ui.Separator:
    return discord.ui.Separator(spacing=discord.SeparatorSpacing.small)


def container(*items: discord.ui.Item, colour: discord.Color | None = None) -> discord.ui.Container:
    box = discord.ui.Container(accent_color=colour or EMBED_COLOR)
    for item in items:
        box.add_item(item)
    return box


def panel(*items: discord.ui.Item, colour: discord.Color | None = None) -> SimpleLayout:
    return SimpleLayout(container(*items, colour=colour))


def notice(message: str, *, emoji: str = "❌") -> SimpleLayout:
    return usage_card(message, emoji=emoji)


def _is_playing(voice: wavelink.Player | None) -> bool:
    # wavelink's ``playing`` only means "connected with a track loaded", so it
    # stays True while paused; the transport buttons need the real state.
    return bool(voice and getattr(voice, "playing", False) and not _is_paused(voice))


def _is_paused(voice: wavelink.Player | None) -> bool:
    return bool(voice and getattr(voice, "paused", False))


def _is_active(voice: wavelink.Player | None) -> bool:
    return _is_playing(voice) or _is_paused(voice)


#: Where the bot caches its own application emoji, by name (set once at startup
#: by ``utils.core.eras.load_application_emojis``).
_APP_EMOJIS_ATTR = "_era_application_emojis"


def filter_presets() -> dict[str, tuple[str, str]]:
    """The node's EQ presets as ``name -> (label, blurb)``.

    Read through ``getattr`` because a cog reload does not re-import
    ``utils.core.lavalink``: a process started before the presets existed would
    otherwise fail to play a song instead of playing it untouched.
    """
    presets = getattr(lavalink, "PRESETS", None) or {}
    return {name: (label, blurb) for name, (label, blurb, _bands) in presets.items()}


def radio_mark(bot: Any) -> str:
    """The station's mark on its cards: the app's own ``radio`` emoji.

    The era module's helper is used when the loaded copy has it, and otherwise
    the emoji cache is read directly: a cog reload does not re-import
    ``utils.core.eras``, so importing the helper *by name* would stop this cog
    loading into a process that started before the helper existed. The heart the
    cards used to carry is the last resort, so a card always renders.
    """
    helper = getattr(eras, "application_emoji", None)
    emoji = helper(bot, "radio") if callable(helper) else None
    if emoji is None:
        cache = getattr(bot, _APP_EMOJIS_ATTR, None) or {}
        emoji = cache.get("radio")
    if emoji is None:
        for candidate in getattr(bot, "emojis", ()) or ():
            if getattr(candidate, "name", "").lower() == "radio":
                emoji = candidate
                break
    return str(emoji) if emoji is not None else "💜"


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------
class StationPlayer:
    """One guild's station: a queue, a history and a voice client."""

    def __init__(self, cog: "Station", guild_id: int) -> None:
        self.cog = cog
        self.guild_id = int(guild_id)
        self.voice: wavelink.Player | None = None
        self.channel_id: int | None = None
        self.invoker_id: int | None = None
        self.message: discord.Message | None = None
        #: The voice channel the station was last on, kept so a dead Lavalink
        #: session can be rejoined without asking the member to run a command.
        self.voice_channel_id: int | None = None
        self.current: radio.Track | None = None
        self.queue: list[radio.Track] = []
        #: Back and forward, the way a browser does it: ``history`` is what
        #: "previous" steps back to and ``future`` is what "next" steps forward
        #: to, so walking back and forth lands on the same songs in order.
        self.history: list[radio.Track] = []
        self.future: list[radio.Track] = []
        #: The track this one took over from, named on the card.
        self.came_from: radio.Track | None = None
        self.loop = False
        self.shuffle = False
        self.autoplay = False
        #: Karaoke mode: play the vocal-suppressed render instead of the track.
        self.karaoke = False
        #: The EQ preset in front of the stream; a key of ``lavalink.PRESETS``.
        self.filter: str = "off"
        #: Parked in a configured channel for good, so it never signs off.
        self.persistent = False
        self.volume = 1.0
        self.paused = False
        #: Timed lyrics for the current track, and the card that follows them.
        self.lyrics: radio.Lyrics | None = None
        self.lyrics_message: discord.Message | None = None
        self._lyrics_task: asyncio.Task | None = None
        self._lyrics_index = -2
        #: Play-clock bookkeeping. ``_started_at`` is ``None`` while paused.
        self._position_base = 0.0
        self._started_at: float | None = None
        self._advance_lock = asyncio.Lock()
        self._skipping = False
        self._idle = False
        #: Autoplay bookkeeping: what we have already played, so the station
        #: doesn't repeat itself, and the refill task that keeps it fed.
        self._autoplay_urls: set[str] = set()
        self._refill_task: asyncio.Task | None = None
        #: 24/7 mode: every autoplay pick is a Juice WRLD song, for good.
        self.juice = False
        #: Juice WRLD titles already played, so the library isn't looped early.
        self._juice_played: set[str] = set()
        #: The card lives in the interface channel and is edited, never reposted.
        self.interface = False
        #: The last level that wasn't zero, so mute can be undone.
        self._last_volume = 1.0

    # -- wiring ----------------------------------------------------------
    @property
    def bot(self) -> commands.Bot:
        return self.cog.bot

    def position(self) -> float:
        """Seconds into the current track, honouring pauses."""
        if self._started_at is None:
            return self._position_base
        return self._position_base + (time.monotonic() - self._started_at)

    def may_control(self, user: discord.abc.User) -> bool:
        """Whether this member may drive the station.

        Delegates to the cog, so the DJ role governs the card's buttons and the
        commands alike rather than the two drifting apart.
        """
        return self.cog.may_control(user, self)

    def in_channel(self, user: discord.abc.User) -> bool:
        """The unlocked rule: whoever started it, or anyone in its channel."""
        user_id = getattr(user, "id", None)
        if user_id is not None and user_id == self.invoker_id:
            return True
        channel = self.voice.channel if self.voice and self.voice.connected else None
        if channel is None:
            return False
        state = getattr(user, "voice", None)
        return state is not None and state.channel == channel

    async def connect(self, channel: discord.VoiceChannel, invoker_id: int | None) -> bool:
        """Join ``channel`` with a Lavalink player.

        The player is a ``VoiceProtocol``, so it is also what
        ``guild.voice_client`` holds from here on; a plain voice client left
        behind by an older build has to go first or it blocks the new one.
        """
        self.invoker_id = invoker_id
        existing = channel.guild.voice_client
        if isinstance(existing, wavelink.Player) and existing.connected:
            if existing.channel != channel:
                await existing.move_to(channel)
            self.voice = existing
            return True
        if existing is not None:
            # Another radio may be holding the connection with its own player
            # still believing it is on air; that has to be shut down properly,
            # or its stream dies under it and the join never completes.
            await self.cog._release_voice(channel.guild)
        if not lavalink.ready():
            logger.warning("radio cannot join %s: no Lavalink node is connected", channel.id)
            self.voice = None
            return False
        try:
            self.voice = await channel.connect(
                cls=wavelink.Player, self_deaf=True, timeout=20.0
            )
        except Exception:
            logger.exception("radio could not join %s", channel.id)
            self.voice = None
            return False
        # The station decides when to sign off, not a node-side timer.
        self.voice.inactive_timeout = None
        self.voice_channel_id = channel.id
        if abs(self.volume - 1.0) > 0.001:
            await self.voice.set_volume(int(self.volume * 100))
        return True

    async def recover(self) -> bool:
        """Come back after the Lavalink session died under the player.

        An expired session takes every player on its node with it and leaves
        this station holding a disconnected ``wavelink.Player``. The channel
        and the song are remembered here, so the station can rejoin, put the
        filters and volume back, and resume the track where it was — no restart
        and no member running a command.
        """
        if self.voice is not None and getattr(self.voice, "connected", False):
            return True

        guild = self.bot.get_guild(self.guild_id)
        if guild is None:
            return False
        channel = (
            guild.get_channel(self.voice_channel_id)
            if self.voice_channel_id is not None
            else None
        )
        if not isinstance(channel, discord.VoiceChannel):
            return False

        track = self.current
        position = self.position() if track is not None else 0.0
        # The clock kept running while the session was down, so an outage must
        # not push playback past the end of the song.
        if track is not None and track.duration:
            position = min(position, max(0.0, track.duration - 3.0))
        was_paused = self.paused

        # The stale player may still be registered as the guild's voice client,
        # which would make a plain ``connect`` hand back the dead one.
        self.voice = None
        if not await self.connect(channel, self.invoker_id):
            return False
        await self._apply_filters()

        if track is not None:
            played = await self.play(
                track,
                push_history=False,
                seek=position,
                reset_future=False,
            )
            if played and was_paused:
                try:
                    await self.voice.pause(True)
                except Exception:
                    logger.exception("radio could not restore its paused state")
                else:
                    self.paused = True
                    self._position_base = position
                    self._started_at = None
                    await self.refresh()
            return played

        if self.queue:
            await self.advance()
        elif self.autoplay:
            # A parked station that was between songs when the node died has
            # nothing to replay, so it is seeded like a fresh park instead.
            seed = await self.cog._seed_track()
            if seed is not None:
                await self.play(seed)
            else:
                await self.advance()
        return True

    # -- playback --------------------------------------------------------
    def _next_queued(self) -> radio.Track | None:
        if not self.queue:
            return None
        if self.shuffle:
            return self.queue.pop(random.randrange(len(self.queue)))
        return self.queue.pop(0)

    async def play(
        self,
        track: radio.Track,
        *,
        push_history: bool = True,
        seek: float = 0.0,
        reset_future: bool = True,
    ) -> bool:
        """Start one track on the node.

        ``push_history`` records the track being replaced on the back stack;
        ``reset_future`` throws the forward stack away because something new is
        starting. ``previous`` and the skip that comes after it turn both off,
        which is what lets back-and-forth land on the same songs. ``seek``
        starts part-way in, which is how a track is restarted in place.
        """
        voice = self.voice
        if voice is None or not voice.connected:
            return False

        playable = await lavalink.playable_for(track)
        if playable is None:
            logger.warning("radio has no source for %r", track.credit)
            return False

        previous = self.current
        try:
            await voice.set_filters(
                lavalink.filters_for(self.filter, karaoke=self.karaoke)
            )
            await voice.play(
                playable,
                replace=True,
                start=max(0, int(seek * 1000)),
                volume=int(self.volume * 100),
                # Anything starting is starting from the top, not paused: a
                # skip out of a pause should be heard, not silently loaded.
                paused=False,
            )
        except Exception:
            logger.exception("radio could not play %s", track.credit)
            return False

        self.current = track
        self.paused = False
        self._idle = False
        self._position_base = max(0.0, seek)
        self._started_at = time.monotonic()
        self._autoplay_urls.add(track.key)
        new_song = previous is not track
        if push_history and previous is not None and new_song:
            self.history.append(previous)
            del self.history[:-HISTORY_LIMIT]
        if new_song:
            # A new song takes the cards over from the last one: they are
            # retired here and the card is sent again underneath this song.
            self.came_from = previous
            await self._retire_cards()
        if reset_future and new_song:
            # Something genuinely new retires the forward stack; stepping back
            # and forward again keeps it, so a restart in place keeps it too.
            self.future.clear()

        await self.cog.load_lyrics(track)
        self.lyrics = self.cog.lyrics_for(track)
        self._lyrics_index = -2
        self._start_lyrics_task()
        self._schedule_prefetch()
        await self.refresh()
        return True

    async def toggle_karaoke(self) -> bool:
        """Flip karaoke mode; the node applies it to the track already playing."""
        self.karaoke = not self.karaoke
        await self._apply_filters()
        await self.refresh()
        return self.karaoke

    async def _apply_filters(self) -> None:
        """Push the current preset and karaoke switch to the node."""
        voice = self.voice
        if voice is None or not voice.connected:
            return
        try:
            await voice.set_filters(
                lavalink.filters_for(self.filter, karaoke=self.karaoke)
            )
        except Exception:
            logger.exception("radio could not apply its filters")

    async def set_filter(self, name: str) -> str:
        """Switch the EQ preset; the node reshapes the stream it is playing."""
        self.filter = name if name in filter_presets() else "off"
        await self._apply_filters()
        await self.refresh()
        return self.filter

    # -- keeping autoplay fed ----------------------------------------------
    def _schedule_prefetch(self) -> None:
        """Top the queue up in the background while autoplay is on.

        A parked 24/7 station should never wait for the current track to end
        before it looks for the next one, so the queue is kept a few tracks deep
        and the node streams each one when its turn comes.
        """
        if not self.autoplay:
            return
        if self._refill_task is not None and not self._refill_task.done():
            return
        self._refill_task = self.bot.loop.create_task(self._refill())

    async def _refill(self) -> None:
        try:
            while self.autoplay and len(self.queue) < PREFETCH_AHEAD:
                track = await self.cog.autoplay_track(self)
                if track is None:
                    return
                self.queue.append(track)
                await self.refresh()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Refilling is only what keeps a 24/7 station rolling: if it fails
            # the station still picks a track when this one ends.
            logger.info("radio refill failed: %s", error)

    async def finished(self) -> None:
        """Move on once Lavalink reports the track ended.

        A dropped stream is the node's problem, not the station's, so there is
        nothing to pick back up here: a track that ended — or failed to load —
        simply hands over to the next one.
        """
        if self.voice is None or not self.voice.connected:
            return
        await self.advance()

    async def advance(self) -> None:
        """Pick and start the next track, serialized so two triggers can't race."""
        async with self._advance_lock:
            voice = self.voice
            if voice is None or not voice.connected:
                return
            if voice.playing:
                return

            skipped = self._skipping
            self._skipping = False

            if skipped and self.future:
                # An explicit skip after stepping back replays the song that
                # "previous" moved away from, the way a browser's forward
                # button does, rather than picking something new.
                track = self.future.pop()
                if await self.play(track, reset_future=False):
                    return

            if self.loop and self.current is not None and not skipped:
                # A replay, not a new song: the forward stack stays put.
                if await self.play(self.current, push_history=False, reset_future=False):
                    return

            while self.queue:
                track = self._next_queued()
                if track is not None and await self.play(track):
                    return

            if self.autoplay:
                # A pick that won't play — a dead upload, a region lock — is
                # not the end of the station: try a few before signing off.
                for _ in range(3):
                    track = await self.cog.autoplay_track(self)
                    if track is None:
                        break
                    if await self.play(track):
                        return

            await self._go_idle()

    async def _go_idle(self) -> None:
        self._idle = True
        self.current = None
        self.lyrics = None
        self._position_base = 0.0
        self._started_at = None
        task = self._refill_task
        self._refill_task = None
        if task is not None and not task.done():
            task.cancel()
        await self._stop_lyrics_task()
        if self.lyrics_message is not None:
            try:
                await self.lyrics_message.delete()
            except discord.HTTPException:
                pass
            self.lyrics_message = None
        await self.refresh()

    async def skip(self) -> bool:
        if not _is_active(self.voice):
            return False
        self._skipping = True
        await self.voice.stop()
        return True

    async def previous(self) -> bool:
        """Step back one track, leaving it on the forward stack for "next"."""
        if not self.history:
            return False
        track = self.history.pop()
        if self.current is not None and self.current is not track:
            self.future.append(self.current)
            del self.future[:-HISTORY_LIMIT]
        if _is_active(self.voice):
            if self.voice.paused:
                await self.voice.pause(False)
            self._skipping = True
            await self.voice.stop()
        async with self._advance_lock:
            played = await self.play(track, push_history=False, reset_future=False)
            if played:
                self._skipping = False
            return played

    async def pause(self) -> bool:
        if not _is_playing(self.voice):
            return False
        self._position_base = self.position()
        self._started_at = None
        await self.voice.pause(True)
        self.paused = True
        await self.refresh()
        return True

    async def resume(self) -> bool:
        if _is_paused(self.voice):
            await self.voice.pause(False)
            self._started_at = time.monotonic()
            self.paused = False
            await self.refresh()
            return True
        if _is_playing(self.voice):
            return False
        await self.advance()
        return True

    async def set_volume(self, percent: int) -> float:
        """Set the output level as a fraction of full scale (0.0 – 2.0).

        The node takes 0–1000 with 100 as unity, so the station's own 0–200%
        range maps straight onto it and the card keeps showing a percentage.
        """
        self.volume = max(0.0, min(2.0, percent / 100.0))
        voice = self.voice
        if voice is not None and voice.connected:
            try:
                await voice.set_volume(int(self.volume * 100))
            except Exception:
                logger.exception("radio could not set its volume")
        return self.volume

    # -- lyrics ----------------------------------------------------------
    def _start_lyrics_task(self) -> None:
        if self.lyrics_message is None or not (self.lyrics and self.lyrics.is_synced):
            return
        if self._lyrics_task is None or self._lyrics_task.done():
            self._lyrics_task = self.bot.loop.create_task(self._lyrics_loop())

    async def _stop_lyrics_task(self) -> None:
        task = self._lyrics_task
        self._lyrics_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _lyrics_loop(self) -> None:
        """Repaint the lyric card only when the highlighted line actually moves."""
        try:
            while True:
                await asyncio.sleep(LYRIC_TICK)
                message = self.lyrics_message
                if message is None or self.lyrics is None or not self.lyrics.is_synced:
                    return
                if not _is_active(self.voice) and not self.paused:
                    return
                index = radio.line_index(self.lyrics.synced, self.position())
                if index != self._lyrics_index:
                    self._lyrics_index = index
                    try:
                        await message.edit(view=LyricsView(self))
                    except discord.NotFound:
                        self.lyrics_message = None
                        return
                    except discord.HTTPException:
                        logger.debug("radio could not update lyrics", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("radio lyrics loop crashed")

    async def show_lyrics(self, channel: discord.abc.Messageable) -> None:
        if self.lyrics_message is not None:
            try:
                await self.lyrics_message.delete()
            except discord.HTTPException:
                pass
            self.lyrics_message = None
            await self._stop_lyrics_task()
            return
        if self.current is None or self.lyrics is None:
            return
        self._lyrics_index = -2
        self.lyrics_message = await channel.send(view=LyricsView(self))
        self._start_lyrics_task()

    # -- card ------------------------------------------------------------
    async def _drop_card(self) -> None:
        """Delete the card posted last, so its stale buttons can't be pressed.

        The interface channel's card *is* the station there, so it is edited in
        place instead of being retired and posted again.
        """
        if self.interface:
            await self.refresh()
            return
        if self.message is None:
            return
        try:
            await self.message.delete()
        except discord.HTTPException:
            pass
        self.message = None

    async def _retire_cards(self) -> None:
        """Clear the last song's cards so the new one starts with a clean pair.

        The controls card is deleted rather than edited, so :meth:`refresh`
        posts a fresh one under the song it belongs to, and the lyric card goes
        with it and stays off: lyrics are only ever pulled up on request, never
        carried over from the song before.
        """
        await self._stop_lyrics_task()
        if self.lyrics_message is not None:
            try:
                await self.lyrics_message.delete()
            except discord.HTTPException:
                pass
            self.lyrics_message = None
        if self.interface:
            # One card for the whole channel: it is the song, so it stays put.
            return
        await self._drop_card()

    async def refresh(self) -> None:
        """Repaint the now-playing card, or post it the first time."""
        view = InterfaceView(self) if self.interface else NowPlayingView(self)
        if self.message is not None:
            try:
                await self.message.edit(view=view)
                return
            except discord.NotFound:
                # The interface card was cleared by hand; put it back rather
                # than leaving the channel without a station in it.
                self.message = None
            except discord.HTTPException:
                logger.exception("radio could not update its card")
                return
        if self.interface:
            # However a command was run, the card belongs in its own channel.
            interface_channel = self.cog.interface_channel_id(self.guild_id)
            if interface_channel is not None:
                self.channel_id = interface_channel
        if self.channel_id is None:
            return
        channel = self.bot.get_channel(self.channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return
        try:
            self.message = await channel.send(view=view)
        except discord.HTTPException:
            logger.exception("radio could not post its card")
            return
        if self.interface:
            await self.cog.remember_interface_message(self)

    async def teardown(self) -> None:
        await self._stop_lyrics_task()
        if self.lyrics_message is not None:
            # The lyric card belongs to a song, so it goes with the station.
            try:
                await self.lyrics_message.delete()
            except discord.HTTPException:
                pass
            self.lyrics_message = None
        task = self._refill_task
        self._refill_task = None
        if task is not None and not task.done():
            task.cancel()
        voice = self.voice
        if voice is not None:
            try:
                if _is_active(voice):
                    await voice.stop()
                if voice.connected:
                    await voice.disconnect(force=True)
            except Exception:
                logger.exception("radio could not leave the voice channel")
        self.voice = None
        self.current = None
        self.lyrics = None
        self.queue.clear()
        self.history.clear()
        self.future.clear()
        self.filter = "off"
        self.came_from = None
        self.persistent = False
        self.juice = False
        self._juice_played.clear()
        self._autoplay_urls.clear()
        self.paused = False
        self._position_base = 0.0
        self._started_at = None
        if self.lyrics_message is not None:
            try:
                await self.lyrics_message.delete()
            except discord.HTTPException:
                pass
            self.lyrics_message = None
        if self.interface:
            # The interface card outlives the station: it drops back to the
            # "nothing playing" state, ready for the next request.
            await self.refresh()
            return
        if self.message is not None:
            try:
                await self.message.edit(
                    view=panel(
                        discord.ui.TextDisplay(
                            f"# {radio_mark(self.bot)} Radio signed off\n"
                            "-# Queue cleared and left the channel."
                        )
                    )
                )
            except discord.HTTPException:
                pass
            self.message = None


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------
class PlayerButton(discord.ui.Button):
    """One transport action, wired straight to the player."""

    def __init__(
        self,
        player: StationPlayer,
        action: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        self.player = player
        self.action = action
        super().__init__(emoji=emoji, style=style, disabled=disabled)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not self.player.may_control(interaction.user):
            await interaction.response.send_message(
                "Join the voice channel to use the radio controls.", ephemeral=True
            )
            return
        await interaction.response.defer()
        await self.player.cog.handle_action(self.player, self.action)


class NowPlayingView(SimpleLayout):
    """The station card: cover, credit, play clock and the transport rows."""

    def __init__(self, player: StationPlayer) -> None:
        self.player = player
        super().__init__(container(*self._body(), colour=self._colour()))

    def _colour(self) -> int:
        if self.player.paused:
            return EMBED_COLORS.get("warning", EMBED_COLOR)
        if _is_playing(self.player.voice):
            return EMBED_COLORS.get("success", EMBED_COLOR)
        return EMBED_COLOR

    def _body(self) -> list[discord.ui.Item]:
        player = self.player
        track = player.current
        if track is None:
            return [
                discord.ui.TextDisplay(
                    f"# {radio_mark(player.bot)} Radio\n"
                    f"-# Nothing playing. `{PREFIX}radio <song or link>` starts it."
                ),
                divider(),
                discord.ui.ActionRow(*self._rows()[0]),
            ]

        credit = track.credit
        if track.source_url:
            credit = f"[{track.credit}]({track.source_url})"
        header = (
            f"# {radio_mark(player.bot)} | Now Playing:\n"
            f"{credit}\n"
            f"Duration: {track.duration_text}"
        )
        if track.requester_id is not None:
            header += f"\nRecommended by <@{track.requester_id}>"
        previous = player.came_from
        if previous is not None and previous is not track:
            header += f"\n-# Finished {previous.credit}"
        preset = filter_presets().get(player.filter)
        if preset and preset[1]:
            header += f"\n-# Filter: {preset[0]}"

        items: list[discord.ui.Item] = []
        if track.artwork:
            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(header),
                    accessory=discord.ui.Thumbnail(media=track.artwork),
                )
            )
        else:
            items.append(discord.ui.TextDisplay(header))

        for row in self._rows():
            items.append(discord.ui.ActionRow(*row))
        flags = self._flags()
        if flags:
            items.append(divider())
            items.append(discord.ui.TextDisplay(f"-# {flags}"))
        return items

    def _flags(self) -> str:
        """The station's switches, shown only when at least one is on."""
        player = self.player
        flags = []
        if player.karaoke:
            flags.append("🎤 karaoke")
        if player.autoplay:
            flags.append("🔁 autoplay")
        if player.loop:
            flags.append("🔂 loop")
        if player.shuffle:
            flags.append("🔀 shuffle")
        return " · ".join(flags)

    def _rows(self) -> list[list[discord.ui.Item]]:
        player = self.player
        playing = _is_playing(player.voice)
        paused = _is_paused(player.voice)
        active = playing or paused
        return [
            [
                PlayerButton(
                    player,
                    "previous",
                    emoji="⏮️",
                    style=discord.ButtonStyle.secondary,
                    disabled=not player.history,
                ),
                PlayerButton(
                    player,
                    "toggle",
                    emoji="⏸️" if playing else "▶️",
                    style=discord.ButtonStyle.success if not playing else discord.ButtonStyle.secondary,
                    disabled=not active and player.current is None,
                ),
                PlayerButton(
                    player,
                    "skip",
                    emoji="⏭️",
                    style=discord.ButtonStyle.secondary,
                    disabled=not active,
                ),
                PlayerButton(
                    player,
                    "stop",
                    emoji="⏹️",
                    style=discord.ButtonStyle.danger,
                ),
                PlayerButton(
                    player,
                    "lyrics",
                    emoji="📜",
                    style=(
                        discord.ButtonStyle.success
                        if player.lyrics_message is not None
                        else discord.ButtonStyle.secondary
                    ),
                    disabled=player.current is None,
                ),
            ],
            [
                PlayerButton(
                    player,
                    "autoplay",
                    emoji="🔁",
                    style=discord.ButtonStyle.success if player.autoplay else discord.ButtonStyle.secondary,
                ),
                PlayerButton(
                    player,
                    "shuffle",
                    emoji="🔀",
                    style=discord.ButtonStyle.success if player.shuffle else discord.ButtonStyle.secondary,
                ),
                PlayerButton(
                    player,
                    "queue",
                    emoji="📋",
                    style=discord.ButtonStyle.secondary,
                ),
                CardVolumeButton(player),
            ],
        ]


# ---------------------------------------------------------------------------
# Volume and search
# ---------------------------------------------------------------------------
class VolumeButton(discord.ui.Button):
    """Nudges the station's volume, or mutes and restores it."""

    def __init__(self, player: StationPlayer, step: int, *, emoji: str) -> None:
        self.player = player
        self.step = step
        super().__init__(emoji=emoji, style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        player = self.player
        if self.step:
            level = int(round(player.volume * 100)) + self.step
        elif player.volume > 0:
            player._last_volume = player.volume
            level = 0
        else:
            level = int(round((player._last_volume or 1.0) * 100))
        await player.set_volume(max(0, min(200, level)))
        if player.interface:
            await player.refresh()
        try:
            await interaction.response.edit_message(view=VolumeView(player))
        except discord.HTTPException:
            logger.debug("could not repaint the volume card", exc_info=True)


class VolumeView(SimpleLayout):
    """A small card for the volume: quieter, mute and louder."""

    def __init__(self, player: StationPlayer) -> None:
        self.player = player
        level = int(round(player.volume * 100))
        super().__init__(
            container(
                discord.ui.TextDisplay(
                    f"# 🔊 Volume\n"
                    f"-# At **{level}%** · 0–200, {VOLUME_STEP} at a time"
                ),
                divider(),
                discord.ui.ActionRow(
                    VolumeButton(player, -VOLUME_STEP, emoji="➖"),
                    VolumeButton(player, 0, emoji="🔇" if level else "🔊"),
                    VolumeButton(player, VOLUME_STEP, emoji="➕"),
                ),
            ),
            timeout=None,
        )


class CardVolumeButton(discord.ui.Button):
    """The volume control on a station card, shown on its own small card."""

    def __init__(self, player: StationPlayer) -> None:
        self.player = player
        super().__init__(emoji="🔊", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not self.player.may_control(interaction.user):
            await interaction.response.send_message(
                "Join the voice channel to use the radio controls.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            view=VolumeView(self.player), ephemeral=True
        )


class SearchModal(discord.ui.Modal, title="Search the station"):
    """Where the interface card's magnifier asks what to play."""

    query = discord.ui.TextInput(
        label="Song, artist or link",
        placeholder="Juice WRLD - Lucid Dreams",
        max_length=120,
    )

    def __init__(self, player: StationPlayer) -> None:
        super().__init__(timeout=180)
        self.player = player

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        value = str(self.query.value or "").strip()
        try:
            results = await lavalink.search(
                value, limit=SEARCH_LIMIT, requester_id=interaction.user.id
            )
        except Exception:
            logger.exception("radio search from the interface failed")
            results = []
        if not results:
            await interaction.followup.send(
                view=notice(
                    NODE_RETRY_HINT
                    if not lavalink.ready()
                    else f"Nothing found for **{value}**."
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            view=SearchResultsView(self.player, value, results), ephemeral=True
        )


class SearchResultSelect(discord.ui.Select):
    """One of a search's results: picking it queues that track."""

    def __init__(self, player: StationPlayer, results: list[radio.Track]) -> None:
        self.player = player
        self.results = results
        super().__init__(
            placeholder="Pick a track to queue...",
            options=[
                discord.SelectOption(
                    label=track.title[:100],
                    value=str(index),
                    description=(track.artist or "Unknown artist")[:100],
                )
                for index, track in enumerate(results[:25])
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        track = self.results[int(self.values[0])]
        await interaction.response.defer()
        queued = await self.player.cog.deliver(
            self.player, track, invoker_id=interaction.user.id
        )
        await interaction.edit_original_response(
            view=panel(
                discord.ui.TextDisplay(
                    f"# {'📻 Queued' if queued else '❌ Could not queue'}\n"
                    f"{track.credit} `[ {track.duration_text} ]`"
                )
            )
        )
        # The picker has done its job, so the confirmation is a passing note.
        # Left alone, an ephemeral message sits in the member's client for a
        # quarter of an hour, which is what a queued card was doing.
        await asyncio.sleep(NOTE_LIFETIME)
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass


class SearchResultsView(SimpleLayout):
    """The search picker the interface opens: a list, and a dropdown."""

    def __init__(
        self, player: StationPlayer, query: str, results: list[radio.Track]
    ) -> None:
        self.player = player
        lines = [
            f"`{index + 1}.` **{track.title}** - {track.artist or 'Unknown'} "
            f"`[ {track.duration_text} ]`"
            for index, track in enumerate(results[:SEARCH_LIMIT])
        ]
        super().__init__(
            container(
                discord.ui.TextDisplay(f"# 🔎 Results for {query}\n" + "\n".join(lines)),
                divider(),
                discord.ui.ActionRow(SearchResultSelect(player, results)),
            ),
            timeout=180,
        )


# ---------------------------------------------------------------------------
# The interface channel
# ---------------------------------------------------------------------------
class InterfaceButton(discord.ui.Button):
    """One control on the interface card."""

    def __init__(
        self,
        player: StationPlayer,
        action: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        self.player = player
        self.action = action
        super().__init__(emoji=emoji, style=style, disabled=disabled)

    async def callback(self, interaction: discord.Interaction) -> None:
        player = self.player
        if not player.may_control(interaction.user):
            await interaction.response.send_message(
                "Join the station's voice channel (or have a DJ do it) to use "
                "these controls.",
                ephemeral=True,
            )
            return

        if self.action == "search":
            await interaction.response.send_modal(SearchModal(player))
            return
        if self.action == "volume":
            await interaction.response.send_message(
                view=VolumeView(player), ephemeral=True
            )
            return
        if self.action == "queue":
            await interaction.response.send_message(
                view=queue_card(player), ephemeral=True
            )
            return
        if self.action == "switch":
            await interaction.response.defer(thinking=True)
            try:
                switched = await asyncio.wait_for(
                    player.cog.toggle_interface_mode(player), timeout=60
                )
            except asyncio.TimeoutError:
                logger.warning("switching to the Juice WRLD radio timed out")
                switched = False
            except Exception:
                logger.exception("could not switch to the Juice WRLD radio")
                switched = False
            if switched:
                message = (
                    "# 🧃 Juice WRLD Radio\n"
                    "-# The card is the Juice WRLD radio now. The 📻 button "
                    "brings the station back."
                )
            else:
                message = (
                    "# ⚠️ Couldn't switch\n"
                    "-# The other radio isn't available, or nothing is in a "
                    "voice channel."
                )
            await interaction.followup.send(
                view=panel(discord.ui.TextDisplay(message)), ephemeral=True
            )
            return

        await interaction.response.defer()
        await player.cog.handle_action(player, self.action)


class InterfaceView(SimpleLayout):
    """The one card an interface channel keeps: the song and every control."""

    def __init__(self, player: StationPlayer) -> None:
        self.player = player
        super().__init__(container(*self._body(), colour=self._colour()), timeout=None)

    def _colour(self) -> int:
        if self.player.paused:
            return EMBED_COLORS.get("warning", EMBED_COLOR)
        if _is_playing(self.player.voice):
            return EMBED_COLORS.get("success", EMBED_COLOR)
        return EMBED_COLOR

    def _text(self) -> str:
        player = self.player
        track = player.current
        if track is None:
            header = (
                f"# {radio_mark(player.bot)} Station\n"
                "-# Type a song name or link in here, or drop an MP3 or MP4 — "
                "it queues and plays."
            )
        else:
            credit = track.credit
            if track.source_url:
                credit = f"[{track.credit}]({track.source_url})"
            header = (
                f"# {radio_mark(player.bot)} | Now playing\n"
                f"**{credit}**\n"
                f"`{radio.clock(player.position())} / {track.duration_text}`"
            )
            if track.requester_id is not None:
                header += f"\n-# Requested by <@{track.requester_id}>"

        flags = [f"🔊 {int(round(player.volume * 100))}%"]
        if player.autoplay:
            flags.append("🔁 autoplay")
        if player.juice:
            flags.append("🧃 Juice WRLD only")
        if player.loop:
            flags.append("🔂 loop")
        if player.shuffle:
            flags.append("🔀 shuffle")
        if player.queue:
            flags.append(f"📋 {len(player.queue)} queued")
        return header + "\n-# " + " · ".join(flags)

    def _body(self) -> list[discord.ui.Item]:
        text = self._text()
        track = self.player.current
        if track is not None and track.artwork:
            items: list[discord.ui.Item] = [
                discord.ui.Section(
                    discord.ui.TextDisplay(text),
                    accessory=discord.ui.Thumbnail(media=track.artwork),
                )
            ]
        else:
            items = [discord.ui.TextDisplay(text)]
        items.append(divider())
        items.append(discord.ui.ActionRow(*self._transport()))
        items.append(discord.ui.ActionRow(*self._tools()))
        return items

    def _transport(self) -> list[discord.ui.Item]:
        player = self.player
        playing = _is_playing(player.voice)
        active = playing or _is_paused(player.voice)
        return [
            InterfaceButton(
                player,
                "previous",
                emoji="⏮️",
                style=discord.ButtonStyle.secondary,
                disabled=not player.history,
            ),
            InterfaceButton(
                player,
                "toggle",
                emoji="⏸️" if playing else "▶️",
                style=(
                    discord.ButtonStyle.secondary
                    if playing
                    else discord.ButtonStyle.success
                ),
                disabled=not active and player.current is None,
            ),
            InterfaceButton(
                player,
                "skip",
                emoji="⏭️",
                style=discord.ButtonStyle.secondary,
                disabled=not active,
            ),
            InterfaceButton(
                player, "stop", emoji="⏹️", style=discord.ButtonStyle.danger
            ),
            # The lyric card is a thing you pull up, not a permanent fixture:
            # pressing this posts it, and the next song takes it away again.
            InterfaceButton(
                player,
                "lyrics",
                emoji="📜",
                style=(
                    discord.ButtonStyle.success
                    if player.lyrics_message is not None
                    else discord.ButtonStyle.secondary
                ),
                disabled=player.current is None,
            ),
        ]

    def _tools(self) -> list[discord.ui.Item]:
        player = self.player
        return [
            InterfaceButton(
                player, "search", emoji="🔎", style=discord.ButtonStyle.primary
            ),
            InterfaceButton(
                player, "queue", emoji="📋", style=discord.ButtonStyle.secondary
            ),
            InterfaceButton(
                player, "volume", emoji="🔊", style=discord.ButtonStyle.secondary
            ),
            InterfaceButton(
                player,
                "autoplay",
                emoji="🔁",
                style=(
                    discord.ButtonStyle.success
                    if player.autoplay
                    else discord.ButtonStyle.secondary
                ),
            ),
            InterfaceButton(
                player, "switch", emoji="🧃", style=discord.ButtonStyle.secondary
            ),
        ]


class LyricsView(SimpleLayout):
    """The timed-lyrics card, with the line being sung set in bold."""

    def __init__(self, player: StationPlayer) -> None:
        self.player = player
        super().__init__(container(*self._body()))

    def _body(self) -> list[discord.ui.Item]:
        player = self.player
        track = player.current
        lyrics = player.lyrics
        if track is None or lyrics is None:
            return [
                discord.ui.TextDisplay(
                    "# 📜 Lyrics\n-# Nothing playing, or no lyrics were found for this track."
                )
            ]

        position = player.position()
        header = (
            f"# 📜 {track.title}\n"
            f"-# {track.artist or 'Unknown artist'}\n"
            f"`{radio.clock(position)} {radio.progress_bar(position, track.duration)} "
            f"{radio.clock(track.duration)}`"
        )
        items: list[discord.ui.Item] = [discord.ui.TextDisplay(header), divider()]

        if lyrics.is_synced:
            items.append(discord.ui.TextDisplay(self._synced_block(lyrics, position)))
        else:
            plain = lyrics.plain.strip() or "No lyrics found."
            items.append(discord.ui.TextDisplay(plain[:3900]))
            items.append(
                discord.ui.TextDisplay("-# No timed lyrics for this track — showing plain text.")
            )
        return items

    @staticmethod
    def _synced_block(lyrics: radio.Lyrics, position: float) -> str:
        lines = lyrics.synced
        current = radio.line_index(lines, position)
        half = LYRIC_WINDOW // 2
        start = max(0, min(current - half, max(0, len(lines) - LYRIC_WINDOW)))
        window = lines[start:start + LYRIC_WINDOW]
        rendered: list[str] = []
        for offset, (_, text) in enumerate(window):
            index = start + offset
            line = text or "♪"
            rendered.append(f"**{line}**" if index == current else f"-# {line}")
        return "\n".join(rendered)


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------
class Station(commands.Cog):
    """Radio: play any song, with live timed lyrics."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.players: dict[int, StationPlayer] = {}
        self.session = aiohttp.ClientSession()
        self._lyrics_cache: dict[tuple[str, str], radio.Lyrics | None] = {}
        #: (channel id, user id) -> the numbered results they were last shown, so
        #: the next bare number they send can be turned into a request.
        self._pending_searches: dict[tuple[int, int], dict[str, Any]] = {}
        #: Interface channels are synced once per start, after the cache is up.
        self._interfaces_ready = False
        #: Whether the health loop has seen the node up, so a recovery happens
        #: on the transition instead of on every check.
        self._node_was_ready = False
        #: Serializes recoveries: the node-ready event and the health loop can
        #: both notice the outage, and two joins would fight over the channel.
        self._recovery_lock = asyncio.Lock()

    async def cog_unload(self) -> None:
        self._node_health.cancel()
        for player in list(self.players.values()):
            await player.teardown()
        self.players.clear()
        await self.session.close()

    # -- helpers ---------------------------------------------------------
    def player_for(self, guild_id: int, *, create: bool = False) -> StationPlayer | None:
        player = self.players.get(int(guild_id))
        if player is None and create:
            player = StationPlayer(self, int(guild_id))
            self.players[int(guild_id)] = player
        return player

    def _station_for(self, voice: Any) -> StationPlayer | None:
        """The station that owns a Lavalink player, or ``None`` if it isn't ours.

        Events arrive for every player on the node, including ones another cog
        or an older station may have left behind, so the guild and the player
        itself both have to match.
        """
        guild = getattr(voice, "guild", None)
        guild_id = getattr(guild, "id", None)
        if guild_id is None:
            return None
        player = self.players.get(int(guild_id))
        if player is None or player.voice is not voice:
            return None
        return player

    def _voice_channel(self, ctx: commands.Context) -> discord.VoiceChannel | None:
        state = getattr(ctx.author, "voice", None)
        channel = getattr(state, "channel", None)
        return channel if isinstance(channel, discord.VoiceChannel) else None

    # -- who may drive the station ----------------------------------------
    def _station_settings(self):
        return getattr(self.bot, "dash_settings", None)

    def dj_role_id(self, guild_id: int) -> int | None:
        """The role allowed to drive the station, or ``None`` for everyone."""
        return dj_role_id_for(self._station_settings(), guild_id)

    def is_dj(self, user: discord.abc.User | None, guild_id: int) -> bool:
        """A DJ: the configured role, a server manager, or the bot's own staff."""
        if user is None:
            return False
        user_id = getattr(user, "id", None)
        if user_id is not None and user_id in set(
            getattr(self.bot, "bot_admin_ids", ()) or ()
        ):
            return True
        if user_id is not None and user_id in (getattr(self.bot, "owner_ids", None) or ()):
            return True
        permissions = getattr(user, "guild_permissions", None)
        if permissions is not None and (
            permissions.administrator or permissions.manage_guild
        ):
            return True
        role_id = self.dj_role_id(guild_id)
        if role_id is None:
            return False
        return any(
            getattr(role, "id", None) == role_id
            for role in (getattr(user, "roles", None) or ())
        )

    def may_control(
        self, user: discord.abc.User | None, player: "StationPlayer | None" = None
    ) -> bool:
        """Whether this member is allowed to drive the station.

        With a DJ role configured, only a DJ gets through. Without one the
        station behaves the way it always has: whoever started it, or anybody
        sitting in its voice channel, can work the controls.
        """
        guild_id = getattr(player, "guild_id", None)
        if guild_id is None:
            guild = getattr(user, "guild", None)
            guild_id = getattr(guild, "id", 0)
        guild_id = int(guild_id or 0)
        if self.is_dj(user, guild_id):
            return True
        if self.dj_role_id(guild_id) is not None:
            return False
        return player is None or player.in_channel(user)

    async def ensure_control(
        self, ctx: commands.Context, player: "StationPlayer | None"
    ) -> bool:
        """Guard a transport command. ``False``, with a reply, when refused."""
        if player is None:
            await ctx.send(view=notice("The station isn't running."))
            return False
        if self.may_control(ctx.author, player):
            return True
        role_id = self.dj_role_id(ctx.guild.id)
        if role_id is not None:
            message = (
                f"Only <@&{role_id}> can drive the station. A DJ can hand the "
                f"controls over with `{PREFIX}dj @role`."
            )
        else:
            message = "Join the station's voice channel to drive it."
        await ctx.send(view=notice(message))
        return False

    async def _toggle_karaoke(
        self, player: "StationPlayer", channel: discord.abc.Messageable | None = None
    ) -> SimpleLayout:
        """Flip karaoke and describe what happened, for button and command alike."""
        if channel is None and player.channel_id is not None:
            candidate = self.bot.get_channel(player.channel_id)
            channel = candidate if isinstance(candidate, discord.abc.Messageable) else None

        on = await player.toggle_karaoke()
        if on:
            card = panel(
                discord.ui.TextDisplay(
                    "# 🎤 Karaoke on\n"
                    "Vocals pulled down and the backing track lifted. It works "
                    "best on songs with a centred lead vocal."
                )
            )
        else:
            card = panel(
                discord.ui.TextDisplay("# 🎙️ Karaoke off\n-# Back to the original mix.")
            )
        if channel is not None:
            try:
                await channel.send(view=card, delete_after=8)
            except discord.HTTPException:
                logger.debug("could not report the karaoke toggle", exc_info=True)
        return card

    async def _toggle_lyrics(
        self, player: "StationPlayer", channel: discord.abc.Messageable
    ) -> None:
        """Show, hide or explain the lyric card — the same answer either way in."""
        if player.current is None:
            await self.note(channel, notice("Nothing is playing right now."))
            return
        if player.lyrics is None:
            await self.note(
                channel,
                notice(f"No lyrics found for **{player.current.title}**.", emoji="📜"),
            )
            return
        await player.show_lyrics(channel)

    def _card_channel(
        self, guild: discord.Guild, voice_channel: discord.VoiceChannel
    ) -> discord.abc.Messageable | None:
        """Where a parked station's card goes.

        The configured request channel when there is one, since that is where
        people already type song names; otherwise the voice channel's own text
        chat, so the controls stay an arm's length from the music.
        """
        settings = self._station_settings()
        text_id = settings.radio_channel_id(guild.id) if settings is not None else None
        if text_id is not None:
            channel = guild.get_channel(text_id)
            if isinstance(channel, discord.abc.Messageable):
                return channel
        if isinstance(voice_channel, discord.abc.Messageable):
            return voice_channel
        return None

    async def _seed_track(self) -> radio.Track | None:
        """Something to open a parked station with when nothing is queued.

        The mixtapes are the music already sitting on this bot, so one of them
        makes a sensible first record; autoplay takes it from there.
        """
        library = getattr(self.bot, "mixtapes", None)
        songs = list(getattr(library, "songs", []) or [])
        if not songs:
            return None
        random.shuffle(songs)
        for song in songs[:5]:
            found = await lavalink.search(f"juice wrld {song.title}", limit=1)
            if found:
                return found[0]
        return None

    async def _bring_station_up(
        self, guild: discord.Guild, voice_channel: discord.VoiceChannel
    ) -> bool:
        """Park the station in ``voice_channel`` and leave it playing forever.

        Shared by ``!radio setvc`` and the startup restore, so the two can
        never disagree about how the 24/7 station comes up. ``False`` means the
        bot couldn't join, which callers report rather than retry.
        """
        player = self.player_for(guild.id, create=True)
        if player is None:
            return False

        already_playing = (
            player.voice is not None
            and player.voice.connected
            and player.voice.channel == voice_channel
            and player.current is not None
        )
        # A resident station is nobody's personal one, so no invoker gets the
        # member shortcut: being in the channel is what unlocks the controls.
        player.invoker_id = None
        player.persistent = True
        # A parked station is a station that never stops, and 24/7 means Juice
        # WRLD: autoplay is the whole point of parking it.
        player.autoplay = True
        player.juice = True
        if not await player.connect(voice_channel, None):
            player.persistent = False
            return False

        # An interface channel is where the card belongs when there is one;
        # otherwise it goes to the request channel, or the voice channel's chat.
        if await self._sync_interface_if_configured(guild) is None:
            card = self._card_channel(guild, voice_channel)
            if card is not None:
                player.channel_id = card.id
            else:
                logger.warning("No text channel to draw the station card in")

        if not already_playing:
            player.queue.clear()
            player.history.clear()
            player.future.clear()
            await player.advance()
            if player.current is None:
                seed = await self._seed_track()
                if seed is not None:
                    await player.play(seed)
        return True

    async def _restore_stations(self) -> None:
        """Bring every parked 24/7 station back up. Safe to call again."""
        settings = self._station_settings()
        if settings is None or not lavalink.ready():
            # Joining without a node leaves a voice client the station cannot
            # use; the health loop calls this again once the node is back.
            return
        for guild in list(self.bot.guilds):
            voice_id = parked_voice_id(settings, guild.id)
            if voice_id is None:
                continue
            channel = guild.get_channel(voice_id)
            if not isinstance(channel, discord.VoiceChannel):
                continue
            player = self.player_for(guild.id)
            if (
                player is not None
                and player.voice is not None
                and player.voice.connected
                and player.voice.channel == channel
            ):
                continue
            if not await self._bring_station_up(guild, channel):
                logger.warning("Could not park the station in %s", channel.id)

    async def _recover_players(self) -> None:
        """Rejoin and resume every station left dead by a Lavalink outage.

        Runs on node-ready and whenever the health loop sees the node come
        back. A station that is still connected is left alone; one that was
        only ever idle (no track, no queue, not parked) has nothing to restore
        and is simply cleaned up.
        """
        if not lavalink.ready():
            return
        async with self._recovery_lock:
            await self._recover_each_player()

    async def _recover_each_player(self) -> None:
        """Rejoin every dead station; called with the recovery lock held."""
        for player in list(self.players.values()):
            if player.voice is not None and getattr(player.voice, "connected", False):
                continue
            if player.voice_channel_id is None:
                continue
            if player.current is None and not player.queue and not player.persistent:
                player.voice = None
                continue
            try:
                await asyncio.wait_for(
                    player.recover(), timeout=VOICE_TIMEOUT + SWITCH_PLAY_TIMEOUT
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "the station in guild %s timed out rejoining after the node came back",
                    player.guild_id,
                )
            except Exception:
                logger.exception(
                    "the station in guild %s could not rejoin after the node came back",
                    player.guild_id,
                )

    # -- the interface channel --------------------------------------------
    def interface_channel_id(self, guild_id: int) -> int | None:
        """The channel this guild uses as the station's interface, if any."""
        return interface_channel_id(self._station_settings(), int(guild_id))

    async def remember_interface_message(self, player: StationPlayer) -> None:
        """Remember which message in the interface channel is the card."""
        if not player.interface or player.message is None:
            return
        await store_interface_message(
            self._station_settings(), player.guild_id, player.message.id
        )

    @staticmethod
    async def _safe_delete(message: discord.Message) -> None:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    @staticmethod
    async def _purge_interface(
        channel: discord.TextChannel, *, keep: set[int]
    ) -> None:
        """Clear everything out of the interface channel except the cards."""
        try:
            async for message in channel.history(limit=200):
                if message.id in keep:
                    continue
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
        except discord.HTTPException:
            logger.debug("could not read the interface channel", exc_info=True)

    async def _sync_interface(
        self, guild: discord.Guild, channel: discord.TextChannel
    ) -> discord.Message | None:
        """Make the channel hold exactly the station card, and nothing else."""
        settings = self._station_settings()
        player = self.player_for(guild.id, create=True)
        if player is None:
            return None

        kept = interface_message_id(settings, guild.id)
        # Whatever radio owns the card right now has to survive the clean-up:
        # the Juice WRLD radio posts its card in this channel too, and its id is
        # remembered in the other cog's settings rather than this one's.
        keep = self._interface_card_ids(guild)
        if kept is not None:
            keep.add(int(kept))
        await self._purge_interface(channel, keep=keep)

        message: discord.Message | None = None
        if kept is not None:
            try:
                message = await channel.fetch_message(kept)
            except discord.HTTPException:
                message = None

        player.interface = True
        player.channel_id = channel.id
        player.message = message
        await player.refresh()
        if player.message is not None and player.message.id != kept:
            await store_interface_message(settings, guild.id, player.message.id)
        return player.message

    async def _sync_interface_if_configured(
        self, guild: discord.Guild
    ) -> discord.Message | None:
        """Bring the interface channel up, if the guild has one configured."""
        channel_id = self.interface_channel_id(guild.id)
        if channel_id is None:
            return None
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        try:
            return await self._sync_interface(guild, channel)
        except Exception:
            logger.exception("Could not set the station's interface up")
            return None

    async def _restore_interfaces(self) -> None:
        """Put every interface channel's card back, once per start."""
        if self._interfaces_ready:
            return
        self._interfaces_ready = True
        for guild in list(self.bot.guilds):
            if self.interface_channel_id(guild.id) is None:
                continue
            try:
                await self._sync_interface_if_configured(guild)
            except Exception:
                logger.exception("Could not restore the interface in %s", guild.id)

    async def _transient(self, channel: discord.abc.Messageable, text: str) -> None:
        """Say something in the interface channel, then take it away again."""
        await self.note(channel, panel(discord.ui.TextDisplay(f"-# {text}")), seconds=6)

    async def note(
        self,
        channel: discord.abc.Messageable | None,
        view: Any,
        *,
        seconds: float | None = NOTE_LIFETIME,
    ) -> discord.Message | None:
        """Say something in passing, then take it away again.

        The station's channels are meant to hold its one card and nothing else,
        so everything it says on the way — queued, failed, switched, refused —
        is deleted after ``seconds`` instead of piling up. ``None`` keeps the
        message for good, which is only right for something the member has to
        read and act on, like a list of search hits.
        """
        if channel is None:
            return None
        try:
            return await channel.send(view=view, delete_after=seconds)
        except discord.HTTPException:
            logger.debug("station could not post a note", exc_info=True)
            return None

    async def deliver(
        self,
        player: StationPlayer,
        track: radio.Track,
        *,
        invoker_id: int | None = None,
    ) -> bool:
        """Play a track now, or queue it when something is already playing."""
        if invoker_id is not None and track.requester_id is None:
            track.requester_id = invoker_id
        if _is_active(player.voice) or player.current is not None:
            player.queue.append(track)
            player._schedule_prefetch()
            await player.refresh()
            return True
        return await player.play(track)

    def _interface_card_ids(self, guild: discord.Guild) -> set[int]:
        """The messages in the interface channel that are the station itself.

        Whatever radio is driving, its card is the one message that stays, so
        every candidate is collected: this station's card and lyric card, the
        Juice WRLD radio's card, and the id remembered across restarts.
        """
        ids: set[int] = set()
        player = self.player_for(guild.id)
        if player is not None:
            for card in (player.message, player.lyrics_message):
                card_id = getattr(card, "id", None)
                if card_id is not None:
                    ids.add(int(card_id))
        jw_cog = self.bot.get_cog("JWRadio")
        jw = jw_cog.get_player(guild.id) if jw_cog is not None else None
        card_id = getattr(getattr(jw, "message", None), "id", None)
        if card_id is not None:
            ids.add(int(card_id))
        remembered = interface_message_id(self._station_settings(), guild.id)
        if remembered is not None:
            ids.add(int(remembered))
        return ids

    def _tidy_interface(self, message: discord.Message) -> None:
        """Clear anything out of the interface channel that is not a card.

        The station answers in place and the card is edited, never reposted, so
        every other message in that channel is by definition passing: a command
        reply, a search list, a confirmation, a loading card. They are removed
        on a timer instead of being left to pile up.
        """
        guild = message.guild
        if guild is None:
            return
        if message.id in self._interface_card_ids(guild):
            return

        async def _remove() -> None:
            await asyncio.sleep(INTERFACE_MESSAGE_LIFETIME)
            # Look again before deleting: a card that was posted a moment ago
            # may not have been recognised as one when this message arrived,
            # and the card is the one thing the channel must never lose.
            if message.id in self._interface_card_ids(guild):
                return
            try:
                await message.delete()
            except discord.HTTPException:
                pass

        self.bot.loop.create_task(_remove())

    async def _handle_interface_message(self, message: discord.Message) -> None:
        """Read one message in the interface channel, then clear it away.

        A song name or link plays; an audio attachment queues the file itself;
        a bare number answers the search that member was last shown. Whatever it
        was, the channel is left holding only the card.
        """
        ctx = await self.bot.get_context(message)
        if ctx.valid:
            # A real command in here is somebody deliberately working the bot.
            return

        jw_cog = self.bot.get_cog("JWRadio")
        jw = jw_cog.get_player(message.guild.id) if jw_cog is not None else None
        if jw is not None and jw.voice is not None and message.guild.voice_client is jw.voice:
            # The Juice WRLD radio has the channel and handles it with its own
            # listener; stepping in here would queue everything twice.
            return

        player = self.player_for(message.guild.id, create=True)
        if player is None:
            return
        player.interface = True
        player.channel_id = message.channel.id

        # A request typed into the interface is enough to start the station, so
        # a member's own voice channel is joined for them.
        if player.voice is None or not player.voice.connected:
            target = getattr(getattr(message.author, "voice", None), "channel", None)
            if isinstance(target, discord.VoiceChannel):
                await player.connect(target, message.author.id)

        media = [
            attachment
            for attachment in message.attachments
            if Path(attachment.filename or "").suffix.lower() in MEDIA_EXTS
            or (attachment.content_type or "").lower().startswith(("audio/", "video/"))
        ]
        if media:
            # Queue first, then clear the upload away: the card is the only
            # thing the channel keeps, and the file is read while it is still
            # on the message. The anti-MP3 filter never sees this channel (see
            # ``moderation.handle_antiaudio_check``), so no warning is posted.
            await self._interface_upload(message, player, media[0])
            await self._safe_delete(message)
            return

        content = (message.content or "").strip()
        if not content:
            await self._safe_delete(message)
            return

        key = (message.channel.id, message.author.id)
        pending = self._pending_searches.get(key)
        match = _PICK_RE.match(content)
        if match is not None and pending is not None:
            if time.time() - float(pending.get("created", 0.0)) <= SEARCH_PICK_TTL:
                results: list[radio.Track] = pending.get("results") or []
                index = int(match.group(1))
                if 1 <= index <= len(results):
                    self._pending_searches.pop(key, None)
                    await self._safe_delete(message)
                    await self.deliver(
                        player, results[index - 1], invoker_id=message.author.id
                    )
                    return

        await self._safe_delete(message)
        await self._interface_request(message, player, content)

    async def _interface_request(
        self, message: discord.Message, player: StationPlayer, query: str
    ) -> None:
        """Resolve a name or link typed into the interface channel and play it."""
        try:
            name, tracks = await lavalink.resolve(
                query, requester_id=message.author.id, session=self.session
            )
        except Exception:
            logger.exception("radio could not resolve an interface request")
            name, tracks = "", []

        if not tracks:
            await self._transient(
                message.channel,
                NODE_RETRY_HINT
                if not lavalink.ready()
                else f"Nothing matched **{query}**.",
            )
            return

        if name and len(tracks) > 1:
            player.queue.extend(tracks[1:] if player.current is None else tracks)
            await self._transient(
                message.channel, f"Queued **{name}** — {len(tracks)} tracks."
            )
            if player.current is None:
                await player.advance()
                if player.current is None:
                    await self._transient(
                        message.channel, f"I couldn't start **{name}**."
                    )
            else:
                await player.refresh()
            return

        if not await self.deliver(player, tracks[0], invoker_id=message.author.id):
            await self._transient(
                message.channel, f"I couldn't play **{tracks[0].credit}**."
            )

    async def _interface_upload(
        self,
        message: discord.Message,
        player: StationPlayer,
        attachment: discord.Attachment,
    ) -> None:
        """Queue a file dropped into the interface channel.

        The node is handed Discord's own CDN link, so nothing is written to
        disk and the file streams straight from the attachment. A video (MP4,
        WebM, MOV) goes down the same path: the node opens the container and
        plays the audio track, so the picture is ignored and only the sound is
        heard. A node that cannot fetch Discord URLs falls back to the name of
        the file, which is what a normal request for it would have been anyway.
        """
        tracks: list[radio.Track] = []
        try:
            _name, tracks = await lavalink.resolve(
                attachment.url, requester_id=message.author.id, session=self.session
            )
        except Exception:
            logger.debug("radio could not load an uploaded file", exc_info=True)

        if not tracks:
            title = Path(attachment.filename or "upload").stem.replace("_", " ").strip()
            if title:
                tracks = await lavalink.search(
                    title, limit=1, requester_id=message.author.id
                )

        if not tracks:
            await self._transient(
                message.channel, f"I couldn't queue **{attachment.filename}**."
            )
            return

        if not await self.deliver(player, tracks[0], invoker_id=message.author.id):
            await self._transient(
                message.channel, f"I couldn't play **{attachment.filename}**."
            )
            return
        await self._transient(message.channel, f"Queued **{attachment.filename}**.")

    # -- switching between the two radios ---------------------------------
    def _background(self, coro: Any, problem: str) -> None:
        """Run ``coro`` off the caller's back, logging whatever it raises.

        The two radios hand over to each other inside a button press, and the
        work that follows — joining, seeking a first song, repainting — talks to
        Discord and to the node. Waiting on all of it is what leaves a member
        watching a spinner, so the slow half runs here instead.
        """
        task = self.bot.loop.create_task(coro)

        def _done(finished: asyncio.Task) -> None:
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                logger.error(problem, exc_info=error)

        task.add_done_callback(_done)

    def _voice_of(self, guild: discord.Guild) -> discord.VoiceChannel | None:
        """The voice channel the station, or the Juice WRLD radio, is in."""
        player = self.player_for(guild.id)
        if player is not None and player.voice is not None and player.voice.connected:
            return player.voice.channel
        cog = self.bot.get_cog("JWRadio")
        jw = cog.get_player(guild.id) if cog is not None else None
        voice = getattr(jw, "voice", None)
        if voice is not None and voice.is_connected():
            return voice.channel
        client = guild.voice_client
        if client is not None and client.channel is not None:
            return client.channel
        return None

    async def _release_voice(self, guild: discord.Guild) -> None:
        """Stop the other radios in this guild and clear the voice connection.

        Three radios can share one guild — the mixtape station, the Juice WRLD
        radio and this one — and ``VoiceChannel.connect()`` short-circuits onto
        whatever ``guild.voice_client`` still holds, so a hand-over that leaves
        one registered times out instead of ever joining. The mixtape is stopped
        through its own teardown (otherwise its ffmpeg pipe dies mid-song and
        logs "I/O operation on closed file"), then the guild is waited on until
        Discord reports no voice client at all.
        """
        mixtape_cog = self.bot.get_cog("Radio")
        getter = getattr(mixtape_cog, "player_for", None)
        if callable(getter):
            try:
                mixtape = getter(int(guild.id))
            except Exception:
                mixtape = None
            if mixtape is not None:
                try:
                    await mixtape.teardown(disconnect=False)
                except Exception:
                    logger.debug("could not stop the mixtape radio", exc_info=True)

        for _ in range(20):
            client = guild.voice_client
            if client is None:
                break
            try:
                await client.disconnect(force=True)
            except Exception:
                logger.debug("could not drop a voice client", exc_info=True)
            await asyncio.sleep(0.25)

        jw_cog = self.bot.get_cog("JWRadio")
        jw = jw_cog.get_player(guild.id) if jw_cog is not None else None
        try:
            if jw is not None and jw.voice is not None and not jw.voice.is_connected():
                jw.voice = None
        except Exception:
            logger.debug("could not clear the Juice WRLD player", exc_info=True)

        if guild.voice_client is not None:
            logger.warning("a voice client would not let go in guild %s", guild.id)

    async def _join_plain(
        self, channel: discord.VoiceChannel, attempts: int = 2
    ) -> Any:
        """Join ``channel`` with a plain voice client, retrying once.

        A handshake that times out leaves nothing usable behind, so clearing the
        connection and trying again is cheap — and is usually enough to ride out
        a gateway event that was missed the first time round.
        """
        for attempt in range(max(1, attempts)):
            if channel.guild.voice_client is not None:
                await self._release_voice(channel.guild)
                await asyncio.sleep(0.5)
            try:
                return await asyncio.wait_for(channel.connect(), timeout=VOICE_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning(
                    "voice handshake for %s timed out (attempt %d)",
                    channel.id,
                    attempt + 1,
                )
            except Exception:
                logger.exception(
                    "could not join %s (attempt %d)", channel.id, attempt + 1
                )
        return None

    async def toggle_interface_mode(self, player: StationPlayer) -> bool:
        """Swap the interface card between the station and Juice WRLD radio."""
        guild = self.bot.get_guild(player.guild_id)
        if guild is None:
            return False
        return await self.switch_to_juice(guild)

    async def switch_to_juice(self, guild: discord.Guild) -> bool:
        """Hand the voice channel, and the card, to the Juice WRLD radio."""
        cog = self.bot.get_cog("JWRadio")
        if cog is None:
            logger.warning("Juice WRLD radio is not loaded, so it cannot take over")
            return False

        player = self.player_for(guild.id)
        voice_channel = self._voice_of(guild)
        if voice_channel is None:
            return False
        card = player.message if player is not None else None

        await self._release_voice(guild)
        if player is not None:
            player.voice = None
            # The station is off the air now, so it has to stop feeding its
            # queue and stop repainting: the card in the interface channel
            # belongs to the Juice WRLD radio until the station is asked back.
            player.message = None
            player.current = None
            player.paused = False
            player._position_base = 0.0
            player._started_at = None
            player.autoplay = False
            player.juice = False
            player.lyrics = None
            task = player._refill_task
            player._refill_task = None
            if task is not None and not task.done():
                task.cancel()
            await player._stop_lyrics_task()
            if player.lyrics_message is not None:
                try:
                    await player.lyrics_message.delete()
                except discord.HTTPException:
                    pass
                player.lyrics_message = None

        jw = cog.get_player(guild.id)
        jw.voice = await self._join_plain(voice_channel)
        if jw.voice is None:
            logger.warning("Juice WRLD radio could not join %s", voice_channel.id)
            return False

        if card is not None:
            # The one card stays exactly where it is; only its contents move.
            # The channel is written first because that resets the radio's
            # remembered message and voice channel.
            cog.set_radio_channel(guild.id, card.channel.id)
            jw.message = card
        cog.update_settings_voice(guild.id, voice_channel.id)
        if card is not None:
            cog.update_settings_message(guild.id, card.id)
        # ``_advance`` asks the Juice WRLD API for a song before it repaints the
        # card, so it runs in the background: the button answers straight away
        # and the card turns into the radio a second later.
        self._background(
            jw._advance(),
            "Juice WRLD radio could not start after the switch",
        )
        return True

    async def switch_to_station(self, guild: discord.Guild) -> bool:
        """Take the voice channel, and the card, back for the station."""
        cog = self.bot.get_cog("JWRadio")
        jw = cog.get_player(guild.id) if cog is not None else None
        voice_channel = self._voice_of(guild)
        if voice_channel is None:
            return False
        card = jw.message if jw is not None else None

        if jw is not None:
            try:
                if jw.voice is not None and jw.voice.is_playing():
                    jw.voice.stop()
            except Exception:
                logger.debug("could not stop the Juice WRLD radio", exc_info=True)
            jw.voice = None
            jw.message = None
            if cog is not None:
                # Stop the Juice WRLD radio watching the interface channel, or
                # its listener would keep eating requests meant for the station.
                cog.set_radio_channel(guild.id, None)

        try:
            await asyncio.wait_for(self._release_voice(guild), timeout=VOICE_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("voice would not be handed over in time for the station")

        player = self.player_for(guild.id, create=True)
        if player is None:
            return False
        player.voice = None
        try:
            joined = await asyncio.wait_for(
                player.connect(voice_channel, None), timeout=VOICE_TIMEOUT
            )
        except asyncio.TimeoutError:
            logger.warning("the station could not join %s in time", voice_channel.id)
            joined = False
        except Exception:
            logger.exception("the station could not join %s", voice_channel.id)
            joined = False
        if not joined:
            return False
        if card is not None:
            player.interface = True
            player.channel_id = card.channel.id
            player.message = card
            # The card is the interface from now on, so a name typed into this
            # channel has to reach the station, not only the buttons.
            await store_interface_channel(
                self._station_settings(), guild.id, card.channel.id
            )
        # The card is repainted before anything is picked, so the switch is seen
        # the moment the button is pressed; the music follows in the background.
        try:
            await asyncio.wait_for(player.refresh(), timeout=15)
        except Exception:
            logger.exception("the station could not repaint the card")
        if player.current is None:
            self._background(
                self._start_after_switch(player),
                "the station could not start playing after the switch",
            )
        return True

    async def _start_after_switch(self, player: StationPlayer) -> None:
        """Give a station that just took the channel back something to play.

        Bounded, because the first pick is a node search and a parked station
        must not wait on one forever: if nothing plays, the card simply stays
        idle with its buttons still working.
        """
        try:
            await asyncio.wait_for(player.advance(), timeout=SWITCH_PLAY_TIMEOUT)
            if player.current is None:
                seed = await asyncio.wait_for(
                    self._seed_track(), timeout=SWITCH_PLAY_TIMEOUT
                )
                if seed is not None:
                    await player.play(seed)
        except asyncio.TimeoutError:
            logger.warning("the station's first pick after the switch timed out")
        except Exception:
            logger.exception("the station could not start after the switch")

    async def cog_load(self) -> None:
        """Connect to Lavalink, then park the 24/7 stations again."""
        # The node is connected in the background: a slow or dead node must not
        # hold up the rest of start-up, and the station reports it when someone
        # actually asks it to play.
        self.bot.loop.create_task(self._connect_node())
        await self._restore_stations()
        if not self._node_health.is_running():
            self._node_health.start()

    async def _connect_node(self) -> None:
        """Bring the Lavalink node up, or say why the station will stay quiet."""
        if not await lavalink.connect(self.bot):
            logger.warning("No Lavalink node is available; the station cannot play")

    @tasks.loop(seconds=NODE_HEALTH_INTERVAL)
    async def _node_health(self) -> None:
        """Bring the station back by itself when its Lavalink session dies.

        wavelink's node status is not enough to trust: a websocket that dies
        with an unhandled error leaves the node marked CONNECTED and no
        reconnect running, which is why the bot used to need a restart. The
        supervisor probes the session and reconnects, then replays whatever was
        on so nobody has to ask again.
        """
        await self.bot.wait_until_ready()
        try:
            up = await lavalink.ensure_connected(self.bot)
        except Exception:
            logger.exception("the Lavalink health check failed")
            return
        if not up:
            self._node_was_ready = False
            return
        was_ready = self._node_was_ready
        self._node_was_ready = True
        # Recovering is idempotent — a station whose voice is still connected
        # is skipped — so it runs every tick: when the health loop moves the
        # pool back off a fallback node the players on that node die after the
        # new node was already ready, and this tick is what rejoins them.
        await self._recover_players()
        if not was_ready:
            await self._restore_stations()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """And on every connect, which is when the channel cache is populated."""
        await self._restore_stations()
        await self._restore_interfaces()

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        """A node came up: bring back what was playing, then parked stations."""
        logger.info(
            "Lavalink node %s is ready%s",
            payload.node.identifier,
            " (session resumed)" if payload.resumed else "",
        )
        self._node_was_ready = True
        await self._recover_players()
        await self._restore_stations()

    @commands.Cog.listener()
    async def on_wavelink_node_closed(self, node: Any, players: Any) -> None:
        """The node went away; the health loop is what brings it back."""
        logger.warning(
            "Lavalink node %s closed; the station will reconnect on its own",
            getattr(node, "identifier", "?"),
        )
        self._node_was_ready = False

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(
        self, payload: wavelink.TrackStuckEventPayload
    ) -> None:
        """A track stalled mid-stream: skip it instead of sitting in silence."""
        player = self._station_for(payload.player)
        logger.warning(
            "Lavalink stalled on %r; moving on", getattr(payload.track, "title", "?")
        )
        if player is None:
            return
        await player.skip()

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        """The node finished a track (or failed it): hand the station the next one."""
        if payload.reason == "REPLACED":
            # Our own play(replace=True) retired it; that caller is doing the
            # work already and must not be handed a second track on top.
            return
        player = self._station_for(payload.player)
        if player is None:
            return
        await player.finished()

    @commands.Cog.listener()
    async def on_wavelink_track_exception(
        self, payload: wavelink.TrackExceptionEventPayload
    ) -> None:
        """A track the node could not decode. Lavalink ends it next, which advances."""
        logger.warning(
            "Lavalink could not play %r: %s",
            getattr(payload.track, "title", "?"),
            payload.exception,
        )

    async def load_lyrics(self, track: radio.Track) -> None:
        """Fetch and memoize lyrics for a track, best-effort."""
        key = (track.title.strip().casefold(), track.artist.strip().casefold())
        if key in self._lyrics_cache:
            return
        try:
            self._lyrics_cache[key] = await radio.fetch_lyrics(
                self.session,
                title=track.title,
                artist=track.artist,
                duration=track.duration,
            )
        except Exception:
            logger.debug("radio could not fetch lyrics", exc_info=True)
            self._lyrics_cache[key] = None

    def lyrics_for(self, track: radio.Track) -> radio.Lyrics | None:
        key = (track.title.strip().casefold(), track.artist.strip().casefold())
        return self._lyrics_cache.get(key)

    def juice_titles(self) -> list[str]:
        """Every Juice WRLD title the bot already has in its mixtape library."""
        library = getattr(self.bot, "mixtapes", None)
        titles: list[str] = []
        for song in list(getattr(library, "songs", []) or []):
            title = str(getattr(song, "title", "") or "").strip()
            # A sped-up or nightcore file in the library would send autoplay
            # looking for that upload, so the station would play fast on
            # purpose. Only plain recordings are candidates.
            if title and not _is_variant(title):
                titles.append(title)
        return titles

    async def _juice_track(
        self, player: StationPlayer, avoid: set[str]
    ) -> radio.Track | None:
        """One Juice WRLD song the station hasn't just played.

        Titles come off the library on disk, so 24/7 mode plays the actual Juice
        WRLD discography rather than whatever a free search happens to surface.
        Each title is looked up once; when every one has been through, the list
        starts again rather than the station going quiet.
        """
        titles = self.juice_titles()
        if not titles:
            return None
        random.shuffle(titles)
        tried = 0
        for title in titles:
            key = title.casefold()
            if key in player._juice_played:
                continue
            tried += 1
            if tried > 8:
                break
            try:
                found = await lavalink.search(
                    f"juice wrld {title}", limit=5, requester_id=player.invoker_id
                )
            except Exception:
                logger.debug("radio juice search failed for %r", title, exc_info=True)
                continue
            for track in found:
                if track.key in avoid or _is_variant(track.title):
                    continue
                player._juice_played.add(key)
                return track
        if player._juice_played:
            player._juice_played.clear()
        return None

    async def autoplay_track(self, player: StationPlayer) -> radio.Track | None:
        """Pick the next track to keep the 24/7 station rolling.

        In 24/7 mode that is always Juice WRLD (see :meth:`_juice_track`).
        Otherwise the same artist comes first, on SoundCloud where underground
        catalogues live; when that is thin the net widens to YouTube — a mix
        around the artist, then a beat tape — so even a small artist never runs
        the queue dry. Anything already queued or already played is skipped, the
        seed's own title is never repeated back, and a pick the node can't play
        simply falls through to the next one.
        """
        last = player.current
        if last is None:
            return None

        avoid = {track.key for track in player.queue} | set(player._autoplay_urls)
        avoid.add(last.key)

        if player.juice:
            track = await self._juice_track(player, avoid)
            if track is not None:
                return track

        seed = (last.artist or last.title).strip()
        if not seed:
            return None
        title = last.title.strip().casefold()

        # The same artist on SoundCloud first, then a wider YouTube search
        # around them, so even a small artist keeps the station rolling. Each
        # query is one node search; the first one with an unused track wins.
        for query, source in (
            (seed, lavalink.FALLBACK_SOURCE),
            (f"{last.title} {last.artist}".strip(), lavalink.FALLBACK_SOURCE),
            (f"{seed} mix", None),
            (f"{seed} type beat", None),
            (seed, None),
        ):
            try:
                pool = await lavalink.search(query, limit=15, source=source)
            except Exception:
                logger.debug("radio autoplay search failed for %r", query, exc_info=True)
                continue
            candidates = [
                track
                for track in pool
                if track.key not in avoid
                and track.title.strip().casefold() != title
                and not _is_variant(track.title)
            ]
            if candidates:
                return random.choice(candidates)
        return None

    async def handle_action(self, player: StationPlayer, action: str) -> None:
        if action == "previous":
            await player.previous()
        elif action == "skip":
            await player.skip()
        elif action == "toggle":
            if _is_playing(player.voice):
                await player.pause()
            else:
                await player.resume()
        elif action == "stop":
            await player.teardown()
            if not player.interface:
                # An interface card has to stay put, so its station stays too.
                self.players.pop(player.guild_id, None)
        elif action == "autoplay":
            player.autoplay = not player.autoplay
            if player.autoplay:
                player._schedule_prefetch()
            await player.refresh()
        elif action == "karaoke":
            await self._toggle_karaoke(player)
        elif action == "shuffle":
            player.shuffle = not player.shuffle
            await player.refresh()
        elif action == "lyrics":
            channel = self.bot.get_channel(player.channel_id) if player.channel_id else None
            if isinstance(channel, discord.abc.Messageable):
                await self._toggle_lyrics(player, channel)
            await player.refresh()
        elif action == "queue":
            channel = self.bot.get_channel(player.channel_id) if player.channel_id else None
            if isinstance(channel, discord.abc.Messageable):
                await self.note(channel, queue_card(player), seconds=30)

    async def _play_request(self, ctx: commands.Context, query: str) -> None:
        query = (query or "").strip()
        if not query:
            player = self.player_for(ctx.guild.id)
            if player is not None and player.current is not None:
                player.channel_id = ctx.channel.id
                await player._drop_card()
                await player.refresh()
                return
            await ctx.send(
                view=notice(
                    f"Give me a song or a link: `{PREFIX}radio through da storm`."
                )
            )
            return

        # Both checks come before resolving rather than after, so someone who
        # may not queue a song isn't made to wait on a download to be refused.
        player = self.player_for(ctx.guild.id)
        if not self.may_control(ctx.author, player):
            role_id = self.dj_role_id(ctx.guild.id)
            await ctx.send(
                view=notice(
                    f"Only <@&{role_id}> can queue songs for the station."
                    if role_id
                    else "Join the station's voice channel to queue songs."
                )
            )
            return
        if player is None and self._voice_channel(ctx) is None:
            await ctx.send(
                view=notice("Join a voice channel first, then start the station.")
            )
            return

        if radio.playlist_source(query) is not None:
            await self._play_playlist(ctx, query)
            return

        loading = await ctx.send(
            view=panel(discord.ui.TextDisplay(f"🔎 Searching for **{query}**…")),
            delete_after=LOADING_LIFETIME,
        )
        try:
            name, tracks = await lavalink.resolve(
                query, requester_id=ctx.author.id, session=self.session
            )
        except Exception:
            logger.exception("radio resolve crashed")
            name, tracks = "", []

        if not tracks:
            await loading.edit(
                view=notice(
                    NODE_RETRY_HINT
                    if not lavalink.ready()
                    else f"Nothing on the node matched **{query}**."
                )
            )
            return

        # A link can turn out to be a whole playlist, not one song.
        if name:
            await self._queue_playlist(ctx, name, tracks, loading=loading)
            return

        await self._start_or_queue(ctx, tracks[0], loading=loading)

    async def _play_playlist(self, ctx: commands.Context, query: str) -> None:
        """Queue everything a pasted playlist holds, playing the first track.

        The node reads a YouTube playlist or SoundCloud set in one call, so the
        whole collection is queued without fetching a single entry. A Spotify
        collection the node cannot read (no LavaSrc plugin) is read from its
        public embed page instead, and its tracks are found by name as they
        reach the front of the queue.
        """
        loading = await ctx.send(
            view=panel(
                discord.ui.TextDisplay(f"🔎 Reading the playlist **{query}**…")
            ),
            delete_after=LOADING_LIFETIME,
        )
        try:
            name, tracks = await lavalink.playlist(
                query, requester_id=ctx.author.id
            )
        except Exception:
            logger.exception("radio could not read a playlist")
            name, tracks = "", []
        if not tracks:
            try:
                name, tracks = await radio.resolve_playlist(
                    self.session, query, requester_id=ctx.author.id
                )
            except Exception:
                logger.debug("radio could not read the playlist page", exc_info=True)
                name, tracks = "", []
        if not tracks:
            await loading.edit(
                view=notice(
                    "I couldn't read that playlist. Spotify playlists have to "
                    "be public, and the link has to point at the playlist "
                    "itself."
                )
            )
            return

        await self._queue_playlist(ctx, name or "Playlist", tracks, loading=loading)

    async def _queue_playlist(
        self,
        ctx: commands.Context,
        name: str,
        tracks: list[radio.Track],
        *,
        loading: discord.Message,
    ) -> None:
        """Put a whole collection on the station: start the first, queue the rest."""
        player = self.player_for(ctx.guild.id, create=True)
        assert player is not None
        on_air = _is_active(player.voice) or player.current is not None
        if not on_air:
            channel = self._voice_channel(ctx)
            if channel is None:
                await loading.edit(
                    view=notice("Join a voice channel first, then start the station.")
                )
                return
            if not await player.connect(channel, ctx.author.id):
                await loading.edit(view=notice("I couldn't join that voice channel."))
                return

        player.channel_id = ctx.channel.id
        first = tracks[0]
        if on_air:
            player.queue.extend(tracks)
            player._schedule_prefetch()
            await loading.edit(view=queued_playlist_card(name, tracks, 0))
            await player.refresh()
            return

        if not await player.play(first):
            await loading.edit(view=notice(f"I couldn't play **{first.title}**."))
            return
        player.queue.extend(tracks[1:])
        player._schedule_prefetch()
        await loading.edit(view=queued_playlist_card(name, tracks, len(tracks) - 1))

    async def _start_or_queue(
        self,
        ctx: commands.Context,
        track: radio.Track,
        *,
        loading: discord.Message | None = None,
    ) -> bool:
        """Give a resolved track to the station: queue it, or start it up.

        Shared by ``!radio <song or link>`` and the number that answers a
        ``!radio search``, so a number in chat behaves exactly like the
        request typed out by hand — including joining the voice channel when the
        station is not on air yet.
        """

        async def report(view: SimpleLayout) -> None:
            """Update the loading card, or post the news if there isn't one."""
            if loading is not None:
                try:
                    await loading.edit(view=view)
                    return
                except discord.HTTPException:
                    logger.debug("radio could not edit its loading card", exc_info=True)
            await self.note(ctx.channel, view)

        player = self.player_for(ctx.guild.id)
        on_air = player is not None and (
            _is_active(player.voice) or player.current is not None
        )

        if not on_air:
            channel = self._voice_channel(ctx)
            if channel is None:
                await report(
                    notice("Join a voice channel first, then start the station.")
                )
                return False
            player = self.player_for(ctx.guild.id, create=True)
            assert player is not None
            if not await player.connect(channel, ctx.author.id):
                await report(notice("I couldn't join that voice channel."))
                return False

        assert player is not None
        player.channel_id = ctx.channel.id

        if on_air:
            position = len(player.queue) + 1
            player.queue.append(track)
            player._schedule_prefetch()
            await report(queued_card(track, position, len(player.queue)))
            await player.refresh()
            return True

        if await player.play(track):
            if loading is not None:
                try:
                    await loading.delete()
                except discord.HTTPException:
                    pass
            return True

        await report(notice(f"I couldn't play **{track.title}**."))
        return False

    # -- commands --------------------------------------------------------
    @commands.group(
        name="radio",
        aliases=["wip", "wipfm", "wipradio"],
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def wipradio(self, ctx: commands.Context, *, query: str = "") -> None:
        f"""Play any song or link on the station.

        Usage: `{PREFIX}radio <song or link>` — joins you and plays it, or
        queues it when something is already on."""
        await self._play_request(ctx, query)

    @wipradio.command(name="play", aliases=["add", "request"])
    @commands.guild_only()
    async def wipradio_play(self, ctx: commands.Context, *, query: str) -> None:
        """Play or queue a song by name or link."""
        await self._play_request(ctx, query)

    @wipradio.command(name="skip", aliases=["next"])
    @commands.guild_only()
    async def wipradio_skip(self, ctx: commands.Context) -> None:
        """Skip to the next track."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        if not await player.skip():
            await ctx.send(view=notice("Nothing is playing right now."))

    @wipradio.command(name="previous", aliases=["prev", "back"])
    @commands.guild_only()
    async def wipradio_previous(self, ctx: commands.Context) -> None:
        """Go back to the last track."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        if not await player.previous():
            await ctx.send(view=notice("There's nothing to go back to yet."))

    @wipradio.command(name="pause")
    @commands.guild_only()
    async def wipradio_pause(self, ctx: commands.Context) -> None:
        """Pause the current track."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        if not await player.pause():
            await ctx.send(view=notice("Nothing is playing right now."))

    @wipradio.command(name="resume", aliases=["unpause"])
    @commands.guild_only()
    async def wipradio_resume(self, ctx: commands.Context) -> None:
        """Resume, or start the next track."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        await player.resume()

    @wipradio.command(name="stop", aliases=["leave", "off", "disconnect"])
    @commands.guild_only()
    async def wipradio_stop(self, ctx: commands.Context) -> None:
        """Clear the queue and leave the voice channel."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        # Stopping a parked station also unpark it, or it would walk straight
        # back into the voice channel on the next restart.
        settings = self._station_settings()
        if parked_voice_id(settings, ctx.guild.id) is not None:
            await store_parked_voice(settings, ctx.guild.id, None)
        await player.teardown()
        self.players.pop(int(ctx.guild.id), None)

    @commands.command(name="dj", aliases=["setdj", "djrole"])
    @commands.guild_only()
    @commands.check_any(commands.is_owner(), commands.has_permissions(manage_guild=True))
    async def dj(self, ctx: commands.Context, *, role: str | None = None) -> None:
        """Set, show or clear the role that may drive the station.

        Usage: `{PREFIX}dj @DJ` — from then on only that role, the server's
        managers and the bot's staff can play songs, skip, change the volume or
        touch autoplay, karaoke and the rest. `{PREFIX}dj off` hands the
        controls back to whoever is in the station's voice channel.
        """
        settings = self._station_settings()

        if role is None:
            current = self.dj_role_id(ctx.guild.id)
            await ctx.send(
                view=panel(
                    discord.ui.TextDisplay(
                        f"# 🎧 DJ role\n"
                        + (
                            f"<@&{current}> may drive the station.\n-# "
                            f"`{PREFIX}dj off` lets anyone in the voice channel "
                            "control it again."
                            if current
                            else "Nobody is set as DJ, so anyone in the "
                            f"station's voice channel can control it.\n-# "
                            f"`{PREFIX}dj @role` changes that."
                        )
                    )
                )
            )
            return

        if role.strip().lower() in {"off", "none", "clear", "disable", "reset"}:
            await store_dj_role(settings, ctx.guild.id, None)
            await ctx.send(
                view=panel(
                    discord.ui.TextDisplay(
                        "# 🎧 DJ role cleared\n"
                        "-# Anyone in the station's voice channel can control it "
                        "again."
                    )
                )
            )
            return

        try:
            target = await commands.RoleConverter().convert(ctx, role)
        except commands.BadArgument:
            await ctx.send(view=notice("That isn't a role I can see."))
            return

        await store_dj_role(settings, ctx.guild.id, target.id)
        await ctx.send(
            view=panel(
                discord.ui.TextDisplay(
                    f"# 🎧 DJ role set\n"
                    f"> **{target.name}**\n\n"
                    "From now on only that role (and the server's managers) can "
                    "play songs, skip, pause, change the volume, or switch "
                    "autoplay, shuffle and karaoke.\n"
                    f"-# `{PREFIX}dj off` hands the controls back to the channel."
                )
            )
        )

    @wipradio.command(name="setvc", aliases=["stationvc", "park"])
    @commands.guild_only()
    @commands.check_any(commands.is_owner(), commands.has_permissions(manage_guild=True))
    async def wipradio_setvc(self, ctx: commands.Context, *, channel: str | None = None) -> None:
        """Park the station in a voice channel, 24/7.

        Usage: `!radio setvc #radio` — the bot joins that channel now and
        again on every start, and with autoplay on it never runs out of music.
        Anyone in the channel can drive its card. `!radio setvc off` releases
        it again.
        """
        settings = self._station_settings()

        if channel is not None and channel.strip().lower() in {
            "off", "none", "clear", "disable", "stop",
        }:
            await store_parked_voice(settings, ctx.guild.id, None)
            player = self.player_for(ctx.guild.id)
            if player is not None:
                await player.teardown()
                self.players.pop(int(ctx.guild.id), None)
            await ctx.send(
                view=panel(
                    discord.ui.TextDisplay(
                        f"# {radio_mark(self.bot)} Station released\n"
                        "-# It won't rejoin on its own any more."
                    )
                ),
                delete_after=5,
            )
            return

        target: discord.VoiceChannel | None = None
        if channel is not None:
            try:
                target = await commands.VoiceChannelConverter().convert(ctx, channel)
            except commands.BadArgument:
                await ctx.send(view=notice("That isn't a voice channel I can join."))
                return
        else:
            target = self._voice_channel(ctx)
            if target is None:
                await ctx.send(
                    view=notice("Join a voice channel first, or name the one to park in.")
                )
                return

        if not target.permissions_for(ctx.guild.me).connect:
            await ctx.send(view=notice(f"I'm not allowed to join **{target.name}**."))
            return

        await store_parked_voice(settings, ctx.guild.id, target.id)

        if not await self._bring_station_up(ctx.guild, target):
            await ctx.send(view=notice("I couldn't join that voice channel."))
            return

        await ctx.send(
            view=panel(
                discord.ui.TextDisplay(
                    f"# {radio_mark(self.bot)} Station parked\n"
                    f"> **{target.mention}**\n\n"
                    "Autoplay is on and stays on: when the queue runs dry I'll "
                    "find more from the same artist, then widen the search so "
                    "the music never stops.\n"
                    f"-# Anyone in the channel can drive the card · "
                    f"`{PREFIX}radio setvc off` releases it."
                )
            ),
            delete_after=6,
        )

    @wipradio.command(name="247", aliases=["24/7", "24-7", "forever", "juice"])
    @commands.guild_only()
    async def wipradio_247(self, ctx: commands.Context) -> None:
        """Stay on air forever, playing Juice WRLD.

        Usage: `{PREFIX}radio 24/7` — autoplay comes on and every pick is a
        Juice WRLD song from the bot's own library, so the station never runs
        dry. Toggling it off hands the station back to normal autoplay.
        """
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        player.juice = not player.juice
        player.autoplay = player.juice
        if player.juice:
            player._juice_played.clear()
            player._schedule_prefetch()
        await player.refresh()
        message = (
            "# 🧃 24/7 on\n"
            "Autoplay stays on and everything it picks is Juice WRLD."
            if player.juice
            else "# ➡️ 24/7 off\n-# Back to normal autoplay."
        )
        await ctx.send(
            view=panel(discord.ui.TextDisplay(message)), delete_after=6
        )

    @commands.command(
        name="radiointerface",
        aliases=["radioui", "stationui", "radiointerfacechannel"],
    )
    @commands.guild_only()
    @commands.check_any(commands.is_owner(), commands.has_permissions(manage_guild=True))
    async def radiointerface(
        self, ctx: commands.Context, *, channel: str | None = None
    ) -> None:
        """Make a channel the station's interface: one card, and nothing else.

        Usage: `!radiointerface #radio` — that channel keeps a single station
        card that is edited as the music changes. Typing a song name or link in
        there plays it, dropping an MP3 or an MP4 queues that file (a video is
        played for its audio track), and the card carries the controls, the
        search picker, the volume and the switch over to the Juice WRLD radio. `!radiointerface off` makes it an ordinary channel
        again.
        """
        settings = self._station_settings()

        if channel is not None and channel.strip().lower() in {
            "off",
            "none",
            "clear",
            "disable",
            "stop",
        }:
            await store_interface_channel(settings, ctx.guild.id, None)
            await store_interface_message(settings, ctx.guild.id, None)
            player = self.player_for(ctx.guild.id)
            if player is not None:
                player.interface = False
                await player.refresh()
            await ctx.send(
                view=panel(
                    discord.ui.TextDisplay(
                        f"# {radio_mark(self.bot)} Interface off\n"
                        "-# That channel is an ordinary one again."
                    )
                ),
                delete_after=6,
            )
            return

        target: discord.TextChannel | None = None
        if channel:
            try:
                target = await commands.TextChannelConverter().convert(ctx, channel)
            except commands.BadArgument:
                await ctx.send(view=notice("That isn't a text channel I can post in."))
                return
        else:
            target = ctx.channel

        me = ctx.guild.me
        if not target.permissions_for(me).manage_messages:
            await ctx.send(
                view=notice(
                    f"I need **Manage Messages** in {target.mention} to keep it "
                    "down to the one card."
                )
            )
            return

        await store_interface_channel(settings, ctx.guild.id, target.id)
        await store_interface_message(settings, ctx.guild.id, None)
        await self._sync_interface(ctx.guild, target)
        await ctx.send(
            view=panel(
                discord.ui.TextDisplay(
                    f"# {radio_mark(self.bot)} Interface set\n"
                    f"> {target.mention}\n\n"
                    "Type a song name or link in there to play it, or drop an "
                    "MP3 or MP4 to queue that file. Search, volume and the switch to "
                    "the Juice WRLD radio are all on the card.\n"
                    f"-# `{PREFIX}radiointerface off` turns it off again."
                )
            ),
            delete_after=8,
        )

    @wipradio.command(name="loop", aliases=["repeat"])
    @commands.guild_only()
    async def wipradio_loop(self, ctx: commands.Context) -> None:
        """Repeat the current track instead of moving on."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        player.loop = not player.loop
        await player.refresh()
        await ctx.send(
            view=panel(
                discord.ui.TextDisplay(
                    f"# {'🔂 Looping' if player.loop else '➡️ Looping off'}"
                )
            ),
            delete_after=5,
        )

    @wipradio.command(name="shuffle")
    @commands.guild_only()
    async def wipradio_shuffle(self, ctx: commands.Context) -> None:
        """Play the queue out of order."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        player.shuffle = not player.shuffle
        await player.refresh()
        await ctx.send(
            view=panel(
                discord.ui.TextDisplay(
                    f"# {'🔀 Shuffle on' if player.shuffle else '➡️ Shuffle off'}"
                )
            ),
            delete_after=5,
        )

    @wipradio.command(name="autoplay", aliases=["radio"])
    @commands.guild_only()
    async def wipradio_autoplay(self, ctx: commands.Context) -> None:
        """Keep going with the same artist when the queue runs dry."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        player.autoplay = not player.autoplay
        if player.autoplay:
            player._schedule_prefetch()
        await player.refresh()
        await ctx.send(
            view=panel(
                discord.ui.TextDisplay(
                    f"# {'🔁 Autoplay on' if player.autoplay else '➡️ Autoplay off'}"
                )
            ),
            delete_after=5,
        )

    @wipradio.command(name="karaoke", aliases=["instrumental", "vocals"])
    @commands.guild_only()
    async def wipradio_karaoke(self, ctx: commands.Context) -> None:
        """Suppress the vocals and push the instrumental up.

        The current track restarts where it was, so nobody loses their place.
        """
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        # The button runs the same helper, so both report the same way.
        await self._toggle_karaoke(player, ctx.channel)

    @wipradio.command(name="filter", aliases=["eq", "filters"])
    @commands.guild_only()
    async def wipradio_filter(self, ctx: commands.Context, *, name: str = "") -> None:
        """Put an EQ preset in front of the music, or list the presets.

        Usage: `{prefix}radio filter bass` — the current track restarts where it
        was, so the change is audible straight away. `{prefix}radio filter off`
        clears it.
        """
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None

        presets = filter_presets()
        key = name.strip().lower()
        if key in {"none", "clear", "default", "reset"}:
            key = "off"
        if not presets:
            # A reloaded cog in a process whose radio module predates the
            # presets: say so instead of pretending the filter worked.
            await ctx.send(
                view=notice(
                    "The filters need a bot restart — they live in a module this "
                    "process loaded before they existed."
                )
            )
            return
        if not key:
            active = (presets.get(player.filter) or ("Off", ""))[0]
            listing = "\n".join(
                f"`{preset}` · {label}`" + ("" if preset != player.filter else " ← on")
                for preset, (label, _chain) in presets.items()
            )
            await ctx.send(
                view=panel(
                    discord.ui.TextDisplay(
                        f"# 🎚️ Filters\n-# Currently **{active}**\n\n{listing}\n\n"
                        f"-# `{PREFIX}radio filter <name>` switches, `{PREFIX}radio filter off` clears."
                    )
                )
            )
            return
        if key not in presets:
            await ctx.send(
                view=notice(
                    f"`{name}` isn't one of my filters — try "
                    + ", ".join(f"`{preset}`" for preset in presets)
                    + "."
                )
            )
            return

        await player.set_filter(key)
        await ctx.send(
            view=panel(discord.ui.TextDisplay(f"# 🎚️ Filter: {presets[key][0]}")),
            delete_after=5,
        )

    @wipradio.command(name="volume", aliases=["vol"])
    @commands.guild_only()
    async def wipradio_volume(self, ctx: commands.Context, percent: int) -> None:
        """Set the output level, 0–200."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        level = await player.set_volume(int(percent))
        await ctx.send(
            view=panel(discord.ui.TextDisplay(f"🔊 Volume set to **{int(level * 100)}%**")),
            delete_after=5,
        )

    @wipradio.command(name="queue", aliases=["q", "list"])
    @commands.guild_only()
    async def wipradio_queue(self, ctx: commands.Context, *, query: str = "") -> None:
        """Show the queue, or add a song to it."""
        if query.strip():
            await self._play_request(ctx, query)
            return
        player = self.player_for(ctx.guild.id)
        if player is None:
            await ctx.send(view=notice("The station isn't running."))
            return
        await self.note(ctx.channel, queue_card(player), seconds=60)

    @wipradio.command(name="remove", aliases=["drop"])
    @commands.guild_only()
    async def wipradio_remove(self, ctx: commands.Context, position: int) -> None:
        """Drop one entry from the queue by its number."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        if not player.queue:
            await ctx.send(view=notice("The queue is empty."))
            return
        if not 1 <= position <= len(player.queue):
            await ctx.send(view=notice(f"Pick a number between 1 and {len(player.queue)}."))
            return
        removed = player.queue.pop(position - 1)
        await player.refresh()
        await ctx.send(
            view=panel(discord.ui.TextDisplay(f"🗑️ Removed **{removed.credit}** from the queue.")),
            delete_after=5,
        )

    @wipradio.command(name="clear", aliases=["wipe"])
    @commands.guild_only()
    async def wipradio_clear(self, ctx: commands.Context) -> None:
        """Empty the queue without stopping what's playing."""
        player = self.player_for(ctx.guild.id)
        if not await self.ensure_control(ctx, player):
            return
        assert player is not None
        player.queue.clear()
        await player.refresh()
        await ctx.send(
            view=panel(discord.ui.TextDisplay("# 🧹 Queue cleared")),
            delete_after=5,
        )

    @wipradio.command(name="now", aliases=["playing", "current"])
    @commands.guild_only()
    async def wipradio_now(self, ctx: commands.Context) -> None:
        """Repost the now-playing card.

        Looking is free: the card's own buttons still ask for the DJ role.
        """
        player = self.player_for(ctx.guild.id)
        if player is None or player.current is None:
            await ctx.send(view=notice("Nothing is playing right now."))
            return
        player.channel_id = ctx.channel.id
        await player._drop_card()
        await player.refresh()

    @wipradio.command(name="lyrics", aliases=["ly", "lrc"])
    @commands.guild_only()
    async def wipradio_lyrics(self, ctx: commands.Context) -> None:
        """Post (or remove) the live, timed-lyrics card."""
        player = self.player_for(ctx.guild.id)
        if player is None:
            await ctx.send(view=notice("The station isn't running."))
            return
        player.channel_id = ctx.channel.id
        await self._toggle_lyrics(player, ctx.channel)

    @wipradio.command(name="search")
    @commands.guild_only()
    async def wipradio_search(self, ctx: commands.Context, *, query: str) -> None:
        """Search the node, then queue whichever number you send back.

        Usage: `!radio search polo g` — the list is remembered for a couple
        of minutes, and the next message you send as a bare number queues that
        track.
        """
        # Names are looked up on YouTube Music first and on SoundCloud when
        # that finds nothing, so a small artist still shows up too.
        results = await lavalink.search(
            query, limit=SEARCH_LIMIT, requester_id=ctx.author.id
        )
        if not results:
            await ctx.send(
                view=notice(
                    NODE_RETRY_HINT
                    if not lavalink.ready()
                    else f"Nothing found for **{query}**."
                )
            )
            return
        results = results[:SEARCH_LIMIT]
        lines = [
            f"`{index + 1}.` **{track.title}** - {track.artist or 'Unknown'} "
            f"`[ {track.duration_text} ]`"
            for index, track in enumerate(results)
        ]
        self._pending_searches[(ctx.channel.id, ctx.author.id)] = {
            "query": query,
            "results": results,
            "created": time.time(),
        }
        await ctx.send(
            view=panel(
                discord.ui.TextDisplay(f"# 🔎 Results for {query}\n" + "\n".join(lines)),
                divider(),
                discord.ui.TextDisplay(
                    f"-# From the node · reply in this channel with a "
                    f"number (1–{len(results)}) to queue it · {ctx.author.mention} "
                    f"· expires in {int(SEARCH_PICK_TTL / 60)} minutes"
                ),
            )
        )

    # -- events ----------------------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """A bare number answers the last search that person was shown.

        Only that person's own pending list answers, so two people searching in
        the same channel never pick from each other's results, and only a
        message that is nothing but a number counts.
        """
        if message.guild is None:
            return
        interface = self.interface_channel_id(message.guild.id)
        if interface is not None and message.channel.id == interface:
            # Everything that is not the card is passing, including whatever the
            # station just replied with, so the channel is kept clean. The
            # station's own notes have to reach here for that to work.
            self._tidy_interface(message)
            if not message.author.bot:
                await self._handle_interface_message(message)
            return
        if message.author.bot:
            return
        key = (message.channel.id, message.author.id)
        pending = self._pending_searches.get(key)
        if pending is None:
            return
        if time.time() - float(pending.get("created", 0.0)) > SEARCH_PICK_TTL:
            self._pending_searches.pop(key, None)
            return

        match = _PICK_RE.match((message.content or "").strip())
        if match is None:
            return

        results: list[radio.Track] = pending.get("results") or []
        index = int(match.group(1))
        if index < 1 or index > len(results):
            await message.reply(
                f"Pick a number between 1 and {len(results)}.", mention_author=False
            )
            return

        self._pending_searches.pop(key, None)
        ctx = await self.bot.get_context(message)
        track = results[index - 1]
        loading = await message.channel.send(
            view=panel(discord.ui.TextDisplay(f"🔎 Fetching **{track.credit}**…")),
            delete_after=LOADING_LIFETIME,
        )
        await self._start_or_queue(ctx, track, loading=loading)


def queued_playlist_card(
    name: str, tracks: list[radio.Track], queued: int
) -> SimpleLayout:
    """The card a pasted playlist gets: what it was, and what came with it."""
    lines = [
        f"`{index + 1}.` **{track.title}** - {track.artist or 'Unknown'}"
        for index, track in enumerate(tracks[:10])
    ]
    if len(tracks) > 10:
        lines.append(f"-# +{len(tracks) - 10} more")
    body = (
        f"# 📻 {'Playing' if queued else 'Queued'} **{name}**\n"
        f"-# {len(tracks)} track{'s' if len(tracks) != 1 else ''} from the playlist"
        + (f" · {queued} waiting" if queued else "")
    )
    return panel(
        discord.ui.TextDisplay(body),
        divider(),
        discord.ui.TextDisplay("\n".join(lines)),
    )


#: Built outside the class so both the cog and the buttons can reach it.
def queued_card(track: radio.Track, position: int, total: int) -> SimpleLayout:
    credit = track.credit
    if track.source_url:
        credit = f"[{track.credit}]({track.source_url})"
    body = discord.ui.TextDisplay(
        f"# 📻 Queued at position {position}\n"
        f"{credit} `[ {track.duration_text} ]`"
    )
    items: list[discord.ui.Item] = [body]
    if track.artwork:
        # Rebuild with a thumbnail section so the queued card looks like the
        # station cards rather than a plain block of text.
        section = discord.ui.Section(
            discord.ui.TextDisplay(body.content),
            accessory=discord.ui.Thumbnail(media=track.artwork),
        )
        items = [section]
    items.append(divider())
    items.append(
        discord.ui.TextDisplay(
            "-# Not the correct track? Try being more specific, or use "
            f"`{PREFIX}radio search`."
        )
    )
    return panel(*items)


def queue_card(player: StationPlayer) -> SimpleLayout:
    items: list[discord.ui.Item] = []
    current = player.current
    if current is not None:
        items.append(discord.ui.TextDisplay(f"# 📻 Now playing\n**{current.credit}**"))
    else:
        items.append(discord.ui.TextDisplay("# 📻 Nothing playing"))
    items.append(divider())
    if player.queue:
        lines = [
            f"`{index + 1}.` **{track.title}** - {track.artist or 'Unknown'} "
            f"`[ {track.duration_text} ]`"
            for index, track in enumerate(player.queue[:20])
        ]
        if len(player.queue) > 20:
            lines.append(f"-# +{len(player.queue) - 20} more")
        items.append(discord.ui.TextDisplay("**Up next**\n" + "\n".join(lines)))
    else:
        items.append(discord.ui.TextDisplay("-# The queue is empty."))
    flags = []
    if player.loop:
        flags.append("🔂 loop")
    if player.shuffle:
        flags.append("🔀 shuffle")
    if player.autoplay:
        flags.append("🔁 autoplay")
    if player.karaoke:
        flags.append("🎤 karaoke")
    if player.persistent:
        flags.append("📻 24/7")
    if flags:
        items.append(divider())
        items.append(discord.ui.TextDisplay("-# " + " · ".join(flags)))
    return panel(*items)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Station(bot))
    logger.debug("Station cog initialized successfully")
