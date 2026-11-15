"""Lavalink backend for the station radio in ``cogs/station.py``.

The station used to fetch its own audio: cobalt, yt-dlp and the song API were
asked for a file, the file was downloaded once and ffmpeg was handed the path.
Playback now goes through a Lavalink node instead. The node searches, streams
and mixes, so a track starts as soon as it is found, a skip is instant, and
karaoke and the EQ presets are node filters rather than ffmpeg chains. Nothing
is cached on disk any more, which also means no expiring CDN links and no
"downloading..." pause between songs.

:data:`NODES` is the whole configuration. Keep one entry, or add more to spread
players across several nodes — wavelink sends each new player to the least busy
one.

**Searching is deliberately forgiving**, because a station is only as good as
its search. A name is looked up on YouTube Music first and on SoundCloud when
that comes back empty; a link is loaded exactly as pasted; and a link the node
cannot load — a Spotify track on a node without the LavaSrc plugin, a dead
SoundCloud post — falls back to the song name hidden in the URL, read from the
public oEmbed page for Spotify.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp
import wavelink

from utils.core.radio import (
    Track,
    is_tweet_url,
    is_url,
    playlist_source,
    query_from_url,
    spotify_track_id,
    tweet_media,
)

logger = logging.getLogger("slimey.lavalink")

#: The Lavalink nodes the station may use, in the order they are tried.
#: ``main`` is the one the station should be on; ``backup`` is only connected
#: to when the main node cannot be reached, so players are not split between a
#: healthy node and a flaky one.
#:#: ``main`` is the one node found that actually gets audio for bot-gated music
#: videos: verified by asking it to stream a gated track and getting bytes back,
#: where every other node and our own host get "This video cannot be loaded".
#:
#: ``backup`` is the Lavalink in ``lavalink/`` next to this project, started with
#: ``cd lavalink && java -Xms128m -Xmx1g -jar Lavalink.jar``. It is ours, and its
#: config is kept current (burner OAuth + remote cipher), but YouTube bot-gates
#: audio from this datacenter IP and it cannot stream most mainstream music:
#: anonymous clients get ``Sign in to confirm you're not a bot`` and the signed-in
#: burner's requests come back ``UNPLAYABLE``. It only plays what YouTube does
#: not gate.

NODES: list[dict[str, str]] = [
    {
        "identifier": "main",
        "uri": "https://lavalink.nazha.online:443",
        "password": "nazhafreelava",
    },
    {
        "identifier": "backup",
        "uri": "http://127.0.0.1:2333",
        "password": "tpne-radio-3f9c1a7d5b2e4f60",
    },
]
#: How long one node gets to answer before the next one is tried. The main
#: node sits behind Cloudflare and its websocket handshake can take well over
#: ten seconds; a shorter wait would hand the station to the local backup, which
#: cannot stream bot-gated music.
NODE_CONNECT_TIMEOUT = 30.0

#: YouTube Music — the widest catalogue for a name search.
DEFAULT_SOURCE = "ytmsearch:"
#: SoundCloud, where underground and unsigned material lives.
FALLBACK_SOURCE = "scsearch:"
#: How many tracks a pasted playlist may queue at once.
PLAYLIST_LIMIT = 50

USER_AGENT = "TPNEbot/1.0 (+lavalink)"
SPOTIFY_OEMBED = "https://open.spotify.com/oembed"

#: ``name -> (label, blurb, equalizer gains by band)``. Lavalink's equalizer
#: has fifteen bands, each gain from ``-0.25`` (muted) to ``1.0`` (doubled).
PRESETS: dict[str, tuple[str, str, dict[int, float]]] = {
    "off": ("Off", "no shaping", {}),
    "bass": (
        "Bass boost",
        "lifts the low end",
        {0: 0.18, 1: 0.22, 2: 0.2, 3: 0.14, 4: 0.08},
    ),
    "deep": (
        "Deep bass",
        "sub frequencies forward",
        {0: 0.25, 1: 0.25, 2: 0.2, 3: 0.1},
    ),
    "clarity": (
        "Clarity",
        "opens the highs",
        {8: 0.1, 9: 0.14, 10: 0.16, 11: 0.18, 12: 0.16, 13: 0.1},
    ),
    "vocal": (
        "Vocal forward",
        "pushes the voice out",
        {4: 0.06, 5: 0.12, 6: 0.18, 7: 0.18, 8: 0.12},
    ),
    "club": (
        "Club",
        "bass and sparkle together",
        {0: 0.16, 1: 0.16, 9: 0.1, 10: 0.12, 13: 0.12, 14: 0.16},
    ),
    "loud": (
        "Loud",
        "every band up",
        {
            0: 0.2,
            1: 0.2,
            2: 0.16,
            3: 0.1,
            4: 0.06,
            5: 0.06,
            6: 0.08,
            7: 0.08,
            8: 0.1,
            9: 0.1,
            10: 0.1,
            11: 0.12,
            12: 0.16,
            13: 0.2,
            14: 0.24,
        },
    ),
}


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------
def _connected(node: Any) -> bool:
    """Whether ``node`` has finished its handshake and can take players."""
    status = getattr(wavelink, "NodeStatus", None)
    if status is None:
        return True
    return getattr(node, "status", None) is status.CONNECTED


def ready() -> bool:
    """Whether at least one node is connected and usable."""
    nodes = wavelink.Pool.nodes
    values = nodes.values() if hasattr(nodes, "values") else nodes
    return any(_connected(node) for node in values)


async def connect(client: Any) -> bool:
    """Connect the pool to :data:`NODES`, once per process.

    ``wavelink.Pool`` is process-wide, so a cog reload finds the nodes already
    connected and leaves them alone rather than stacking a second websocket on
    top of the first. The entries are tried in order and the first one that
    answers is the node the station stays on: a backup is only connected to
    when the main node is down, never alongside it, so players are not split
    across two nodes and the radio does not half-work on a flaky one. ``False``
    means nothing could be reached, which callers report instead of pretending
    the station is on air.
    """
    if wavelink.Pool.nodes:
        # Something is already in the pool: it is either connected or already
        # reconnecting by itself, and a second node on top would only stack
        # another websocket beside it.
        return True

    for entry in NODES:
        node = wavelink.Node(
            identifier=entry.get("identifier") or "main",
            uri=entry["uri"],
            password=entry["password"],
            # The station signs itself off; Lavalink's own inactivity timer
            # would otherwise fire while a parked 24/7 station is simply idle.
            inactive_player_timeout=None,
        )
        try:
            # Bounded: a node that never answers must not stall start-up, and
            # must not keep the backup from being tried.
            await asyncio.wait_for(
                wavelink.Pool.connect(nodes=[node], client=client),
                timeout=NODE_CONNECT_TIMEOUT,
            )
            # ``Pool.connect`` returns once the websocket is opened, not once
            # the handshake has finished, so the node is still CONNECTING here.
            # Poll for it, otherwise a perfectly good node is reported as dead
            # and the station refuses to play until the node-ready event fires.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + NODE_CONNECT_TIMEOUT
            while not _connected(node) and loop.time() < deadline:
                await asyncio.sleep(0.2)
        except Exception as error:
            logger.warning(
                "Lavalink node %s (%s) did not answer: %s",
                node.identifier,
                entry["uri"],
                error,
            )
        if _connected(node):
            logger.info(
                "Connected to Lavalink node %s at %s", node.identifier, entry["uri"]
            )
            return True
        # A node that only half-answered is dropped again, so it cannot sit in
        # the pool retrying while the next one is used. ``disconnect`` only
        # exists in older wavelink builds; ``close`` is the current name.
        try:
            closer = getattr(node, "disconnect", None) or node.close
            await closer()
        except Exception:
            logger.debug("could not drop node %s", node.identifier, exc_info=True)

    logger.error("Could not connect to any Lavalink node")
    return False


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------
def filters_for(name: str = "off", *, karaoke: bool = False) -> wavelink.Filters:
    """The node filters for one preset, plus karaoke when it is switched on.

    A preset is one equalizer curve, so switching it takes effect on the track
    already playing — no restart, no lost place. Karaoke is Lavalink's own
    filter, which notches out the centre band a lead vocal usually sits in.
    """
    filters = wavelink.Filters()
    _label, _blurb, gains = PRESETS.get(name, PRESETS["off"])
    filters.equalizer.set(
        bands=[{"band": band, "gain": gains.get(band, 0.0)} for band in range(15)]
    )
    if karaoke:
        filters.karaoke.set(level=1.0, mono_level=1.0, filter_band=220.0, filter_width=100.0)
    return filters


# ---------------------------------------------------------------------------
# Searching
# ---------------------------------------------------------------------------
def to_track(playable: Any, requester_id: int | None = None) -> Track:
    """Wrap a Lavalink ``Playable`` in the station's own track record.

    ``encoded`` is kept so the track can be played, and replayed, without
    searching for it a second time.
    """
    length = getattr(playable, "length", 0) or 0
    return Track(
        title=(getattr(playable, "title", "") or "Unknown title").strip(),
        artist=(getattr(playable, "author", "") or "").strip(),
        duration=(length / 1000.0) if length else None,
        artwork=getattr(playable, "artwork", None),
        source_url=getattr(playable, "uri", None),
        requester_id=requester_id,
        source=getattr(playable, "source", None) or "lavalink",
        encoded=getattr(playable, "encoded", None),
    )


def _playables(result: Any) -> list[Any]:
    """The tracks out of a search result, whether a list or a playlist."""
    if isinstance(result, wavelink.Playlist):
        return list(result.tracks)
    return list(result or [])


async def _load(query: str, *, source: str | None = None) -> Any:
    """Ask the node for ``query``, returning its raw result or an empty list."""
    if not ready():
        return []
    try:
        return await wavelink.Playable.search(query, source=source)
    except Exception as error:
        logger.info("Lavalink could not load %r: %s", query, error)
        return []


async def _tweet_playable(
    query: str, session: aiohttp.ClientSession | None = None
) -> tuple[Any, str, str, float | None] | None:
    """``(playable, title, artist, duration)`` for the audio of a post link.

    The node has no source that reads a post, so the media behind it is looked
    up (yt-dlp first, with a configured cobalt instance as the second opinion)
    and the node is asked to load that URL — the same path an uploaded MP4
    takes, where the picture is ignored and only the audio track is streamed.
    """
    if not is_tweet_url(query):
        return None
    own = session is None
    session = session or aiohttp.ClientSession()
    try:
        media = await tweet_media(session, query)
    except Exception as error:
        logger.info("Could not read the post %s: %s", query, error)
        return None
    finally:
        if own:
            await session.close()

    if media is None:
        return None
    media_url, title, artist, duration = media
    found = _playables(await _load(media_url))
    if not found:
        logger.info("The node could not load the media behind %s", query)
        return None
    return found[0], title, artist, duration


async def _tweet_track(
    query: str, requester_id: int | None, session: aiohttp.ClientSession | None = None
) -> Track | None:
    """The station's track for a post link, or ``None`` when nothing plays."""
    resolved = await _tweet_playable(query, session)
    if resolved is None:
        return None
    playable, title, artist, duration = resolved
    track = to_track(playable, requester_id)
    track.title = title or track.title
    track.artist = artist or track.artist
    track.duration = track.duration or duration
    # The post itself is what the card links and what a replay re-resolves,
    # not the twimg URL, which is one of several renditions and can go stale.
    track.source_url = query
    track.source = "twitter"
    return track


async def search(
    query: str,
    *,
    limit: int = 10,
    source: str | None = None,
    requester_id: int | None = None,
) -> list[Track]:
    """Search the node, trying both catalogues before giving up.

    ``source`` picks the backend (``"ytmsearch:"`` or ``"scsearch:"``); a name
    with no source given is looked up on YouTube Music, then on SoundCloud if
    that found nothing.
    """
    query = (query or "").strip()
    if not query or not ready():
        return []

    if is_url(query):
        # A post link keeps its video behind a page the node cannot read, so it
        # is resolved to a media URL first; every other link is loaded as is.
        if is_tweet_url(query):
            tweet = await _tweet_track(query, requester_id)
            return [tweet] if tweet is not None else []
        result = await _load(query)
    else:
        result = await _load(query, source=source or DEFAULT_SOURCE)
        if not _playables(result) and source is None:
            result = await _load(query, source=FALLBACK_SOURCE)

    return [to_track(playable, requester_id) for playable in _playables(result)[:limit]]


async def playable_for(track: Track) -> Any | None:
    """The node's ``Playable`` for a station track, loading it if need be.

    A track that came from the node carries its encoded form, so this is one
    local call. A track that was only ever a name — a Spotify playlist entry,
    say — is searched for here, and the encoded form is remembered on it so the
    next play (or a replay after "previous") costs nothing.
    """
    if track.encoded:
        try:
            found = await wavelink.Pool.fetch_tracks(track.encoded)
        except Exception:
            logger.info("Stale encoded track for %r, loading it again", track.credit)
            found = []
        candidates = _playables(found)
        if candidates:
            return candidates[0]
        track.encoded = None

    query = (track.source_url or f"{track.title} {track.artist}").strip()
    if not query or not ready():
        return None

    if is_tweet_url(query):
        # A saved queue entry carries the post link, not the media URL, so a
        # replay after a restart resolves the post again instead of asking the
        # node to read it and giving up.
        resolved = await _tweet_playable(query)
        if resolved is not None:
            playable, _title, _artist, duration = resolved
            track.encoded = getattr(playable, "encoded", None)
            track.duration = track.duration or duration
            return playable

    result = await _load(query, source=None if is_url(query) else DEFAULT_SOURCE)
    if not _playables(result) and not is_url(query):
        result = await _load(query, source=FALLBACK_SOURCE)
    candidates = _playables(result)
    if not candidates and is_url(query):
        # A stored link can rot: the upload was taken down, or YouTube now wants
        # a login for it and every client refuses. The song itself is usually
        # still on YouTube Music, so the name is worth one more try before the
        # station calls the track unplayable.
        name = f"{track.title} {track.artist}".strip()
        if name:
            result = await _load(name, source=DEFAULT_SOURCE)
            if not _playables(result):
                result = await _load(name, source=FALLBACK_SOURCE)
            candidates = _playables(result)
            if candidates:
                logger.info(
                    "Stored link for %r is dead; playing %r found by name",
                    query,
                    name,
                )
    if not candidates:
        return None

    chosen = candidates[0]
    track.encoded = getattr(chosen, "encoded", None)
    track.artwork = track.artwork or getattr(chosen, "artwork", None)
    track.source_url = track.source_url or getattr(chosen, "uri", None)
    length = getattr(chosen, "length", 0) or 0
    if length and not track.duration:
        track.duration = length / 1000.0
    return chosen


# ---------------------------------------------------------------------------
# Resolving
# ---------------------------------------------------------------------------
async def _spotify_query(url: str, session: aiohttp.ClientSession | None = None) -> str:
    """The song name behind a Spotify link, read from its public oEmbed page.

    Used only when the node itself cannot load the link, which is what happens
    on a node without the LavaSrc plugin. It costs one request and needs no
    credentials.
    """
    own = session is None
    session = session or aiohttp.ClientSession()
    try:
        async with session.get(
            SPOTIFY_OEMBED,
            params={"url": url},
            timeout=aiohttp.ClientTimeout(total=10),
            headers={"User-Agent": USER_AGENT},
        ) as response:
            if response.status != 200:
                return ""
            data = await response.json(content_type=None)
    except Exception:
        logger.info("Could not read the Spotify link %s", url)
        return ""
    finally:
        if own:
            await session.close()
    return str((data or {}).get("title") or "").strip()


async def resolve(
    query: str,
    *,
    requester_id: int | None = None,
    limit: int = PLAYLIST_LIMIT,
    session: aiohttp.ClientSession | None = None,
) -> tuple[str, list[Track]]:
    """``(playlist name, tracks)`` for a request; the name is empty for one song.

    A link is loaded as pasted, so a YouTube playlist or a SoundCloud set comes
    back as the whole collection in one call — no per-entry downloads, since
    the node streams each track when it plays. A name is searched. Either way,
    a link that loads nothing falls back to the name inside it.
    """
    query = (query or "").strip()
    if not query or not ready():
        return "", []

    if is_tweet_url(query):
        tweet = await _tweet_track(query, requester_id, session)
        if tweet is None:
            # A post link is not a song name. The node cannot read the page, and
            # the last word of the URL ("status") would match some unrelated
            # song, so a post that resolves to nothing reports nothing.
            return "", []
        return "", [tweet]

    result = await _load(query, source=None if is_url(query) else DEFAULT_SOURCE)

    if isinstance(result, wavelink.Playlist):
        tracks = [to_track(item, requester_id) for item in list(result.tracks)[:limit]]
        return (getattr(result, "name", "") or "Playlist"), tracks

    tracks = [to_track(item, requester_id) for item in _playables(result)[:limit]]
    if not tracks and not is_url(query):
        # YouTube Music had nothing; SoundCloud carries plenty it misses.
        fallback = await _load(query, source=FALLBACK_SOURCE)
        tracks = [to_track(item, requester_id) for item in _playables(fallback)[:limit]]
    if tracks:
        return "", tracks[:1] if not is_url(query) else tracks

    if not is_url(query):
        return "", []

    # The link itself is unplayable. Search for the song name behind it.
    name = query_from_url(query)
    if spotify_track_id(query):
        name = await _spotify_query(query, session) or name
    if not name:
        return "", []
    found = await search(name, limit=limit, requester_id=requester_id)
    if found:
        logger.info("Lavalink played %r via its name (%s)", name, query)
    return "", found[:1]


async def playlist(query: str, *, requester_id: int | None = None) -> tuple[str, list[Track]]:
    """Read a pasted playlist through the node, or ``("", [])`` if it isn't one."""
    if playlist_source(query) is None:
        return "", []
    name, tracks = await resolve(query, requester_id=requester_id)
    return (name or "Playlist"), tracks
