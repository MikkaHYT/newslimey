"""Browse a whole Juice WRLD era: ``!era outsiders``, ``!era drfl``, ...

The juicewrld.io API gives every song and version an era code (``GBGR``,
``DRFL``, ``OUT`` and so on). This cog lists the songs in one era in a
paginated embed, and accepts the shorthand people actually type — ``drfl``,
``death race``, ``gbgr``, ``goodbye``, ``wod``, ``wrld``, ``outsiders``,
``jw3``, ``jute``, ``jw999``.

    !era                 every era and what to type for it
    !era drfl            Death Race For Love
    !era gbgr            Goodbye & Good Riddance
    !era wod             WRLD On Drugs
    !era outsiders       Outsiders (also ``jw3``)
"""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
import discord
from discord.ext import commands

from config import EMBED_COLOR
from utils.core.eras import emoji_for_era, resolve_era
from utils.core.paginator import Paginator
from utils.cooldown import unified_cooldown

logger = logging.getLogger("discord.client")

JUICEWRLD_API = "https://juicewrld.io/api/v1"
#: Songs shown per page. Keeps each embed well clear of Discord's 4096-char cap.
PER_PAGE = 18
#: How long a fetched era's song list is reused before it is fetched again.
ERA_TTL = 3600.0
#: The v1 endpoint pages by offset, so a huge era still arrives in one list.
PAGE_SIZE = 200
MAX_PAGES = 20
#: Studio session file dumps are catalogued under the era too, but they are not
#: songs, so the list leaves them out.
SONG_STATUSES = "released,leaked,unsurfaced,misc"

#: Which version of a song represents its family in the list. A released
#: album track wins over a leak, which wins over an unsurfaced entry.
_STATUS_RANK = {"released": 0, "leaked": 1, "unsurfaced": 2, "misc": 3}


class Era(commands.Cog, name="Era"):
    """Every song in a Juice WRLD era, in one paginated card."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None
        self._eras: list[dict] | None = None
        self._songs: dict[str, tuple[float, list[dict]]] = {}

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "SlimeyMusicHub/1.0"}
        )

    async def cog_unload(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def _get(self, path: str, params: dict | None = None):
        if self.session is None:
            return None
        url = path if path.startswith("http") else JUICEWRLD_API + path
        try:
            async with self.session.get(url, params=params) as response:
                if response.status != 200:
                    return None
                return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def fetch_eras(self) -> list[dict]:
        if self._eras is not None:
            return self._eras
        data = await self._get("/eras")
        eras = data.get("data") if isinstance(data, dict) else None
        self._eras = [era for era in eras or [] if isinstance(era, dict)]
        return self._eras

    @staticmethod
    def _one_per_family(songs: list[dict]) -> list[dict]:
        """Keep one entry per song, not one per leak.

        v1 lists every version separately; an era card reads better as songs.
        The tracker's order is kept, and a released version replaces a leaked
        one when both exist.
        """
        chosen: dict[str, dict] = {}
        for song in songs:
            if not isinstance(song, dict):
                continue
            family = str(song.get("family") or song.get("id") or "")
            if not family:
                continue
            existing = chosen.get(family)
            if existing is None or (
                _STATUS_RANK.get(str(song.get("status")), 9)
                < _STATUS_RANK.get(str(existing.get("status")), 9)
            ):
                chosen[family] = song
        return list(chosen.values())

    async def fetch_era_songs(self, era_code: str) -> list[dict]:
        cached = self._songs.get(era_code)
        if cached and time.time() - cached[0] < ERA_TTL:
            return cached[1]

        songs: list[dict] = []
        url = "/songs"
        params: dict | None = {
            "era": era_code,
            "status": SONG_STATUSES,
            "limit": PAGE_SIZE,
        }
        for _ in range(MAX_PAGES):
            data = await self._get(url, params)
            if not isinstance(data, dict):
                break
            results = data.get("data") or []
            songs.extend(song for song in results if isinstance(song, dict))
            url = (data.get("meta") or {}).get("next")
            params = None
            if not url or not results:
                break

        songs = self._one_per_family(songs)
        self._songs[era_code] = (time.time(), songs)
        return songs

    def build_embeds(self, era: dict, songs: list[dict]) -> list[discord.Embed]:
        era_code = str(era.get("code") or era.get("slug") or "Era")
        era_name = str(era.get("name") or era_code)
        emoji = emoji_for_era(self.bot, era_code)
        badge = f"{emoji} " if emoji else ""
        title = f"{badge}{era_name}"
        short = str(era.get("shortName") or "").strip()
        if short and short.casefold() != era_name.casefold():
            title += f" — {short}"

        total_pages = max(1, (len(songs) + PER_PAGE - 1) // PER_PAGE)
        embeds: list[discord.Embed] = []
        for index in range(0, len(songs), PER_PAGE):
            chunk = songs[index : index + PER_PAGE]
            lines: list[str] = []
            for song in chunk:
                name = str(song.get("title") or "Unknown").strip()
                dates = song.get("dates") or {}
                date = dates.get("released") or dates.get("surfaced") or {}
                bits = [
                    str(song.get("status") or "").replace("-", " ").title(),
                    str(song.get("versionLabel") or "").strip(),
                    str((song.get("duration") or {}).get("text") or "").strip(),
                    str(date.get("text") or "").strip() if isinstance(date, dict) else "",
                ]
                detail = " · ".join(bit for bit in bits if bit)
                line = f"• **{name}**"
                if detail:
                    line += f"\n-# {detail}"
                lines.append(line)
            embed = discord.Embed(
                title=title if index == 0 else f"{badge}{era_name} (cont.)",
                description="\n".join(lines)[:4096] or "No songs found.",
                color=EMBED_COLOR,
            )
            embed.set_footer(
                text=f"Page {index // PER_PAGE + 1}/{total_pages} · {len(songs)} song(s)"
            )
            embeds.append(embed)
        return embeds

    @commands.hybrid_command(
        name="era",
        aliases=["eras", "findera"],
        description="Show every song from a Juice WRLD era",
    )
    @commands.guild_only()
    @unified_cooldown(10)
    async def era(self, ctx: commands.Context, *, query: str = None) -> None:
        """List a whole era, or every era when no name is given."""
        async with ctx.typing():
            eras = await self.fetch_eras()

        if not query or not query.strip():
            if not eras:
                await ctx.reply("I couldn't reach the era list right now.")
                return
            lines = []
            for era in eras:
                code = str(era.get("code") or era.get("slug") or "").strip()
                name = str(era.get("name") or "").strip()
                emoji = emoji_for_era(self.bot, code)
                badge = f"{emoji} " if emoji else ""
                counts = era.get("counts") or {}
                line = f"{badge}**{name}** (`{code}`)"
                songs = counts.get("songs")
                versions = counts.get("versions")
                if isinstance(songs, int):
                    line += f" — {songs} song(s)"
                    if isinstance(versions, int) and versions != songs:
                        line += f" · {versions} version(s)"
                lines.append(line)
            embed = discord.Embed(
                title="🎵 Juice WRLD eras",
                description="\n".join(lines)[:4096],
                color=EMBED_COLOR,
            )
            embed.set_footer(
                text="Try !era drfl · !era gbgr · !era wod · !era outsiders"
            )
            await ctx.reply(embed=embed)
            return

        era_code = resolve_era(query, eras)
        if era_code is None:
            await ctx.reply(
                f"I don't know an era called `{query.strip()}`. "
                "Run `!era` to see the list."
            )
            return

        era = next(
            (
                entry
                for entry in eras
                if str(entry.get("code") or entry.get("slug")) == era_code
            ),
            {"code": era_code, "name": era_code},
        )

        async with ctx.typing():
            songs = await self.fetch_era_songs(era_code)
        if not songs:
            await ctx.reply(
                f"I couldn't find any songs for the **{era.get('name') or era_code}** era."
            )
            return

        embeds = self.build_embeds(era, songs)
        paginator = Paginator(self.bot, embeds, ctx, invoker=ctx.author.id)
        await paginator.start()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Era(bot))
