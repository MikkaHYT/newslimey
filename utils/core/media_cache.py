"""Cache + host media for the ``snip`` / ``erafind`` / ``cover`` commands.

The reference bot handed cached media out through its web dashboard. This bot
has no dashboard, so the same "local cache" mode is backed by a Cloudflare R2
bucket: a file is downloaded once, kept in ``.cache/media`` and uploaded to
``Media/<kind>/<filename>``, and the bucket's public URL is what the command
shows. Cached media goes to the bucket in ``altbucket.json`` when that file is
present, so the main bucket holds only the mixtapes and member uploads, and
falls back to the ``R2_*`` bucket otherwise.

Nothing is stored at source quality. Artwork is re-encoded to WebP and snippet
video to 720p h264 on the way into the bucket (see :func:`_prepare`): a 3000px
PNG shown as a Discord thumbnail costs about twenty times the bytes it needs.
Audio never passes through this module, so it is stored exactly as uploaded.

The ``Media/`` folders are also what the bucket's lifecycle rules expire
(``Media/Snippets/`` after 7 days, ``Media/Covers/`` after 14). A cached file
whose object was purged is simply re-uploaded the next time it is shown, so
the cache stays self-refilling while the bucket stays small.

Everything stays optional. When the ``R2_*`` variables are missing the media
commands fall back to direct links (see :mod:`utils.core.file_mode`), so
nothing here has to be configured to keep them working.

Configuration:

    R2_PUBLIC_BASE_URL   the bucket's public subdomain — required for hosting
    R2_MEDIA_PREFIX      bucket folder for cached media (default ``Media``)
    R2_MEDIA_CACHE_DIR   where files are cached locally
                         (default ``.cache/media``)
"""

from __future__ import annotations

import asyncio
import io
import logging
import mimetypes
import os
import subprocess
from pathlib import Path

from utils.core.r2 import R2Client, R2Config, alt_config

logger = logging.getLogger("slimey.media_cache")

ROOT = Path(__file__).resolve().parent.parent.parent


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _cache_root() -> Path:
    value = _env("R2_MEDIA_CACHE_DIR")
    if not value:
        return ROOT / ".cache" / "media"
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


#: Local cache directories the media commands write into. The bucket keys
#: mirror these names, so a snippet cached at ``SNIPPET_CACHE_DIR/<hash>.mp4``
#: is served from ``Media/Snippets/<hash>.mp4``.
MEDIA_CACHE_DIR = _cache_root()
SNIPPET_CACHE_DIR = MEDIA_CACHE_DIR / "snippets"
COVER_CACHE_DIR = MEDIA_CACHE_DIR / "covers"

#: Bucket folder everything cached lands under.
MEDIA_PREFIX = (_env("R2_MEDIA_PREFIX", "Media").strip("/") or "Media")

#: Longest edge a hosted cover is kept at. The commands only ever show artwork
#: as a Discord thumbnail, so a 3000px source is bytes nobody can see.
COVER_MAX_EDGE = 1400
COVER_WEBP_QUALITY = 80

#: Snippet encode target. 720p is enough for Discord's player, and h264 at
#: CRF 28 lands at roughly a tenth of the source's bitrate for the same
#: picture; both are far below what the API hands out.
SNIPPET_MAX_HEIGHT = 720
SNIPPET_CRF = 28
SNIPPET_AUDIO_KBPS = 96
#: One ffmpeg pass, run in a worker thread.
SNIPPET_ENCODE_TIMEOUT = 180

_kinds: dict[str, str] = {"Snippets": "Snippets", "Covers": "Covers"}

_client: R2Client | None = None
_client_checked = False


def _client_instance() -> R2Client | None:
    """The bucket client, built once: the media bucket, else the main one.

    ``altbucket.json`` points cached media at a bucket of its own (see
    :func:`utils.core.r2.alt_config`); without it this is the ``R2_*`` bucket
the rest of the bot uses. Returns ``None`` when neither is configured, which
    is the normal state for a bot that only ever uses direct links.
    """
    global _client, _client_checked
    if _client_checked:
        return _client
    _client_checked = True
    config = alt_config() or R2Config.from_env()
    if config is not None:
        _client = R2Client(config)
        logger.info("Cached media is hosted on R2 (%s)", config.label)
    return _client


def _key(kind: str, filename: str) -> str:
    return f"{MEDIA_PREFIX}/{_kinds.get(kind, kind)}/{filename}"


def _content_type(filename: str) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def hosting_available() -> bool:
    """Whether cached media can actually be served (bucket + public domain)."""
    client = _client_instance()
    return client is not None and bool(client.config.public_base_url)


def hosting_base() -> str | None:
    """The public domain cached media is served from, or ``None``."""
    client = _client_instance()
    if client is None or not client.config.public_base_url:
        return None
    return client.config.public_base_url


def url_is_current(url: str | None) -> bool:
    """Whether ``url`` points at the bucket that hosts cached media now.

    A cached record made before the media bucket changed still holds the old
    domain, so it is treated as a miss and re-resolved. The file itself is on
    disk, so that costs an upload rather than a download — and it is what
    keeps a cached link alive once the old bucket expires its objects.
    """
    base = hosting_base()
    if not base or not url:
        return True
    return str(url).startswith(f"{base}/")


def media_url(kind: str, filename: str) -> str | None:
    """The bucket's public URL for a cached file, or ``None`` without hosting."""
    client = _client_instance()
    if client is None:
        return None
    return client.public_url(_key(kind, filename))


def snippet_media_url(filename: str) -> str | None:
    return media_url("Snippets", filename)


def cover_media_url(filename: str) -> str | None:
    return media_url("Covers", filename)


def _encode_cover(data: bytes) -> tuple[bytes, str] | None:
    """Re-encode ``data`` as WebP at :data:`COVER_MAX_EDGE`, or ``None``.

    ``None`` means "upload the original": Pillow is an optional dependency, and
    an animated or unreadable file is not artwork this can safely rewrite.
    """
    try:
        from PIL import Image
    except ImportError:
        logger.warning("Pillow is not installed; covers are uploaded unshrunk")
        return None

    try:
        with Image.open(io.BytesIO(data)) as opened:
            if getattr(opened, "is_animated", False):
                return None
            opened.load()
            frame = opened.copy()
    except Exception:
        logger.warning("Could not read a cover for re-encoding", exc_info=True)
        return None

    if frame.mode not in ("RGB", "RGBA"):
        frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
    frame.thumbnail((COVER_MAX_EDGE, COVER_MAX_EDGE), Image.LANCZOS)

    buffer = io.BytesIO()
    try:
        frame.save(buffer, "WEBP", quality=COVER_WEBP_QUALITY, method=6)
    except Exception:
        logger.warning("Could not re-encode a cover to WebP", exc_info=True)
        return None
    return buffer.getvalue(), "image/webp"


def _encode_snippet(path: Path) -> tuple[bytes, str] | None:
    """Re-encode a cached snippet to 720p h264, or ``None`` to keep it as-is."""
    out = path.with_name(f"{path.stem}.r2encode.mp4")
    command = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(path),
        # Only ever scale down: a clip already shorter than 720p keeps its size.
        "-vf",
        f"scale=-2:'min({SNIPPET_MAX_HEIGHT},ih)'",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        str(SNIPPET_CRF),
        "-c:a",
        "aac",
        "-b:a",
        f"{SNIPPET_AUDIO_KBPS}k",
        "-movflags",
        "+faststart",
        str(out),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=SNIPPET_ENCODE_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.warning("ffmpeg could not re-encode %s", path, exc_info=True)
        return None

    try:
        if result.returncode != 0:
            logger.warning(
                "ffmpeg failed on %s: %s",
                path,
                result.stderr.decode("utf-8", "replace")[-400:],
            )
            return None
        return out.read_bytes(), "video/mp4"
    except OSError:
        logger.warning("Could not read the re-encoded snippet %s", out, exc_info=True)
        return None
    finally:
        out.unlink(missing_ok=True)


async def _prepare(
    kind: str, path: Path, filename: str, data: bytes
) -> tuple[bytes, str]:
    """The bytes to put in the bucket and the Content-Type that describes them.

    Only the two cached-media kinds are re-encoded; anything else is uploaded
    exactly as it was cached. The encoder's output is used only when it is
    actually smaller, so a file that is already lean never gets worse.

    The bucket key keeps the source extension (``<hash>.png``), which is why
    the stored Content-Type is what says what the bytes really are.
    """
    if kind == "Covers":
        encoded = await asyncio.to_thread(_encode_cover, data)
    elif kind == "Snippets":
        encoded = await asyncio.to_thread(_encode_snippet, path)
    else:
        return data, _content_type(filename)

    if encoded is None:
        return data, _content_type(filename)

    payload, content_type = encoded
    if len(payload) >= len(data):
        return data, _content_type(filename)

    logger.info(
        "Re-encoded %s for the bucket: %.1f MiB -> %.1f MiB",
        filename,
        len(data) / 2**20,
        len(payload) / 2**20,
    )
    return payload, content_type


async def ensure_uploaded(kind: str, filename: str, path: Path) -> bool:
    """Upload ``path`` to the bucket under ``kind`` if it isn't already there.

    A ``HEAD`` first keeps a repeat request (or a restart that still has the
    local cache) from re-uploading a file the bucket already holds — including
    one the lifecycle rules purged, which this then puts back.
    """
    client = _client_instance()
    if client is None:
        return False

    key = _key(kind, filename)
    if await client.head(key) is not None:
        return True

    try:
        data = await asyncio.to_thread(Path(path).read_bytes)
    except OSError:
        logger.warning("Could not read cached media %s", path, exc_info=True)
        return False

    payload, content_type = await _prepare(kind, Path(path), filename, data)
    return await client.put(key, payload, content_type)


async def ensure_media(kind: str, filename: str, path: Path) -> str | None:
    """Upload a cached file if needed and return the URL to show for it.

    Only public-domain URLs are handed back: a presigned link would expire
    while it sat in the snippet/cover manifest, which caches results across
    restarts.
    """
    client = _client_instance()
    if client is None or not client.config.public_base_url:
        return None
    await ensure_uploaded(kind, filename, path)
    return client.public_url(_key(kind, filename))
