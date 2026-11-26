"""Public preview pages for bucket files, from Slimey Drive.

``!upload`` puts a member's file on the Cloudflare R2 bucket under
``uploads/<user>/<file>``. The drive (see ``API.md``) publishes that folder, so
asking its bot API about the key returns a page wrapped around the very same
object: an inline player, the file's size and type, a download button, and
OpenGraph tags so the link previews in Discord.

The drive never receives the bytes — it checks the object exists with a
``HeadObject`` and builds the URLs — so the bot keeps uploading to R2 exactly
as before and only the link it hands back changes.

The page route is public and addressed by the bucket key, so when the link API
has nothing for a key the drive's own page is built and checked instead of
falling back to the raw bucket link. That keeps ``!upload`` on the drive even
while its bot API is down, and a page that isn't there is never handed out.

Configuration is by environment variable, and the whole integration is optional:

    DRIVE_BASE_URL     public origin of the drive, e.g. ``https://drive.example.com``
    DRIVE_BOT_API_KEY  the shared secret from the drive's ``BOT_API_KEY``

With either unset the drive is off and callers keep the plain bucket link, so
a bot with no drive behaves as it always did. Every failure is logged and
answered with ``None`` for the same reason: a drive that is down must not cost
someone the upload that already succeeded.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.parse
from dataclasses import dataclass

import aiohttp

from utils.core.http_session import borrowed

logger = logging.getLogger("slimey.drive")

TIMEOUT = aiohttp.ClientTimeout(total=10)
#: The API allows 300 calls a minute per key, so a 429 means something upstream
#: is off; one short retry covers a blip. 5xx is retried for the same reason —
#: Cloudflare answers a sleeping tunnel with a 502 before the drive sees it.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_DELAY = 2.0
#: The folder the drive publishes member uploads under, and the route it serves
#: that folder's pages from. Both are part of its public URL scheme: the page
#: for a key is ``/public/<published folder>/<the rest of the key>``.
PUBLIC_FOLDER = "Uploads"
PAGE_ROUTE = "public"


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


@dataclass(slots=True, frozen=True)
class DriveConfig:
    """Where the drive is and how to prove we may ask it for links."""

    base_url: str
    api_key: str

    @classmethod
    def from_env(cls) -> "DriveConfig | None":
        """The config, or ``None`` when the drive isn't set up."""
        base_url = _env("DRIVE_BASE_URL").rstrip("/")
        api_key = _env("DRIVE_BOT_API_KEY")
        if not (base_url and api_key):
            if base_url or api_key:
                # Half a configuration is worth saying out loud: the command
                # silently keeps the bucket link and looks like it worked.
                logger.warning(
                    "Drive is only half configured — set both `DRIVE_BASE_URL` "
                    "and `DRIVE_BOT_API_KEY` to hand out drive links."
                )
            return None
        return cls(base_url=base_url, api_key=api_key)


@dataclass(slots=True, frozen=True)
class DriveLink:
    """The drive's answer for one bucket key (see ``API.md`` §5)."""

    key: str
    name: str
    size: int
    mime: str
    category: str
    #: The link to post: the drive page, with player, info and a Download button.
    page_url: str
    #: The same bytes as an attachment, and as an inline stream (Range-capable).
    download_url: str
    raw_url: str
    #: 1200×630 JPEG preview — the image itself for pictures, else a card.
    thumbnail_url: str
    inline_viewable: bool = False
    embeddable_image: bool = False
    embeddable_media: bool = False


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _flag(data: dict, key: str) -> bool:
    return data.get(key) is True


def _as_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _page_path(key: str) -> str:
    """``key`` as the drive's page route spells it, percent-encoded per segment.

    The bot uploads under a lower-case ``uploads/`` while the drive publishes
    the folder as ``Uploads/``, so the first segment is normalised and every
    segment is quoted the way the drive would receive it from a browser.
    """
    parts = [part for part in key.split("/") if part]
    if parts and parts[0].lower() == PUBLIC_FOLDER.lower():
        parts[0] = PUBLIC_FOLDER
    else:
        parts.insert(0, PUBLIC_FOLDER)
    return "/".join(urllib.parse.quote(part, safe="") for part in parts)


async def _page_link(config: DriveConfig, key: str) -> DriveLink | None:
    """The drive's page for ``key``, built from the key and checked first.

    Used when the link API produced nothing: the drive answers its page route
    for the very same object even while ``/api/bot/links`` claims it isn't in
    the bucket. The page is fetched before it is returned, so an object the
    drive really can't serve still falls back to the bucket link rather than a
    dead page.
    """
    if not key:
        return None
    url = f"{config.base_url}/{PAGE_ROUTE}/{_page_path(key)}"
    try:
        async with borrowed() as session:
            async with session.get(url, timeout=TIMEOUT) as response:
                if response.status != 200:
                    logger.info(
                        "Drive page for %s answered %s; keeping the bucket link",
                        key,
                        response.status,
                    )
                    return None
    except Exception:
        logger.warning("Drive page check failed for %s", key, exc_info=True)
        return None

    logger.info(
        "Drive link API returned no page for %s; using the drive's public page", key
    )
    return DriveLink(
        key=key,
        name=key.rsplit("/", 1)[-1],
        size=0,
        mime="",
        category="",
        page_url=url,
        download_url="",
        raw_url="",
        thumbnail_url="",
    )


async def link_for(key: str) -> DriveLink | None:
    """The drive page for bucket ``key``, or ``None`` when it is unavailable.

    ``key`` is sent exactly as uploaded — the API is case-sensitive about
    everything past the ``Uploads/`` folder, and the bot's files live under a
    lower-case ``uploads/`` the drive accepts as the same public folder.
    """
    config = DriveConfig.from_env()
    if config is None or not key:
        return None

    for attempt in range(2):
        link, status = await _request(config, key)
        if link is not None:
            return link
        if status not in RETRY_STATUSES or attempt:
            return await _page_link(config, key)
        await asyncio.sleep(RETRY_DELAY)
    return await _page_link(config, key)


async def _request(
    config: DriveConfig, key: str
) -> "tuple[DriveLink | None, int | None]":
    """One ``POST /api/bot/links`` call: the link (or ``None``), and status."""
    try:
        async with borrowed() as session:
            async with session.post(
                f"{config.base_url}/api/bot/links",
                json={"path": key},
                timeout=TIMEOUT,
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                },
            ) as response:
                status = response.status
                # Read the body as text first: a proxy error (Cloudflare's 502
                # page) is HTML, and ``response.json()`` would raise instead of
                # reporting the failure.
                body = await response.text()
    except Exception:
        logger.warning("Drive link request failed for %s", key, exc_info=True)
        return None, None

    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    if status != 200:
        # Collapse whitespace: a proxy error page is a whole HTML document, and
        # one log line is enough to name the problem.
        detail = " ".join(str(data.get("error") or body).split())[:200]
        logger.warning(
            "Drive link failed for %s (%s): %s", key, status, detail or "no detail"
        )
        return None, status

    page_url = _text(data, "pageUrl") or _text(data, "url")
    if not page_url:
        logger.warning("Drive link for %s carried no page URL", key)
        return None, status

    return (
        DriveLink(
            key=_text(data, "key") or key,
            name=_text(data, "name") or key.rsplit("/", 1)[-1],
            size=_as_int(data.get("size")),
            mime=_text(data, "mime"),
            category=_text(data, "category"),
            page_url=page_url,
            download_url=_text(data, "downloadUrl"),
            raw_url=_text(data, "rawUrl"),
            thumbnail_url=_text(data, "thumbnailUrl"),
            inline_viewable=_flag(data, "inlineViewable"),
            embeddable_image=_flag(data, "embeddableImage"),
            embeddable_media=_flag(data, "embeddableMedia"),
        ),
        status,
    )


# ---------------------------------------------------------------------------
# Upload statistics
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class UploadObject:
    """One file in the drive's published uploads folder."""

    user: str
    key: str
    name: str
    size: int
    #: POSIX timestamp of the object's last write, or ``0`` when unknown.
    uploaded_at: float
    page_url: str = ""


@dataclass(slots=True, frozen=True)
class Uploader:
    """One uploader's totals, with their newest file when there is one."""

    name: str
    count: int
    size: int
    latest: UploadObject | None = None


@dataclass(slots=True, frozen=True)
class UploadStats:
    """The drive's upload statistics (see ``GET /api/bot/uploadstats``)."""

    generated_at: float
    prefix: str
    uploaders_total: int
    files_total: int
    size_total: int
    uploaders: tuple[Uploader, ...] = ()
    recent: tuple[UploadObject, ...] = ()
    truncated: bool = False
    #: Set only when the request asked about one uploader.
    user: Uploader | None = None
    user_files: tuple[UploadObject, ...] = ()


def _upload_object(data: dict, user: str = "") -> UploadObject | None:
    key = _text(data, "key")
    if not key:
        return None
    return UploadObject(
        user=_text(data, "user") or user,
        key=key,
        name=_text(data, "name") or key.rsplit("/", 1)[-1],
        size=_as_int(data.get("size")),
        uploaded_at=_as_int(data.get("lastModified")) / 1000,
        page_url=_text(data, "url"),
    )


def _uploader(data: dict) -> Uploader | None:
    name = _text(data, "name")
    if not name:
        return None
    latest = data.get("latest")
    return Uploader(
        name=name,
        count=_as_int(data.get("count")),
        size=_as_int(data.get("bytes")),
        latest=_upload_object(latest, name) if isinstance(latest, dict) else None,
    )


async def upload_stats(
    *, user: str | None = None, limit: int = 25
) -> UploadStats | None:
    """Upload counts per person from the drive, or ``None`` when unavailable.

    ``user`` asks for one uploader's full file list; ``limit`` caps how many
    uploaders come back in the ordered summary. Nothing here mutates the
    bucket, so a failed call simply leaves the command with nothing to show.
    """
    config = DriveConfig.from_env()
    if config is None:
        return None

    params = {"limit": str(max(1, limit))}
    if user:
        params["user"] = user

    try:
        async with borrowed() as session:
            async with session.get(
                f"{config.base_url}/api/bot/uploadstats",
                params=params,
                headers={"Authorization": f"Bearer {config.api_key}"},
                timeout=TIMEOUT,
            ) as response:
                status = response.status
                body = await response.text()
    except Exception:
        logger.warning("Drive upload stats request failed", exc_info=True)
        return None

    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    if status != 200:
        detail = " ".join(str(data.get("error") or body).split())[:200]
        logger.warning(
            "Drive upload stats failed (%s): %s", status, detail or "no detail"
        )
        return None

    totals = data.get("totals")
    if not isinstance(totals, dict):
        totals = {}

    uploaders = tuple(
        parsed
        for entry in data.get("uploaders") or []
        if isinstance(entry, dict) and (parsed := _uploader(entry))
    )
    recent = tuple(
        parsed
        for entry in data.get("recent") or []
        if isinstance(entry, dict) and (parsed := _upload_object(entry))
    )

    detail_user = None
    user_files: tuple[UploadObject, ...] = ()
    raw_user = data.get("user")
    if isinstance(raw_user, dict):
        detail_user = _uploader(raw_user)
        user_files = tuple(
            parsed
            for entry in raw_user.get("files") or []
            if isinstance(entry, dict)
            and (parsed := _upload_object(entry, detail_user.name if detail_user else ""))
        )

    return UploadStats(
        generated_at=_as_int(data.get("generatedAt")) / 1000,
        prefix=_text(data, "prefix") or PUBLIC_FOLDER,
        uploaders_total=_as_int(totals.get("users")),
        files_total=_as_int(totals.get("count")),
        size_total=_as_int(totals.get("bytes")),
        uploaders=uploaders,
        recent=recent,
        truncated=_flag(data, "truncated"),
        user=detail_user,
        user_files=user_files,
    )
