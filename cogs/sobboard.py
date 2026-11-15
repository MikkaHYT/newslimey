"""The sob board: messages that collect enough 😭 reactions are reposted.

Configured per server, in the same shape as any other board command:

    !sobboard set #channel      where entries are posted
    !sobboard threshold 3       how many sobs a message needs

Every 😭 reaction re-counts the message and keeps its entry in step: posted once
the count reaches the threshold, edited as more sobs arrive, and taken down
again if the sobs drop back below it. Only the emoji matters; the counts the
``!sobs`` command reports are maintained separately by ``cogs.misc``.

An entry carries the original author, the message text, a **Jump to Message**
link and a footer with the sob count, the source channel and when the message
was sent.

Its media comes along too. The first picture on the message — an uploaded
image or GIF, an image link, or the GIF a Tenor/Giphy page unfurled into —
becomes the entry's image, so it renders on the board instead of appearing as
a bare URL. Everything else (extra pictures, videos, files and spoilers) is
linked underneath, since an embed can only carry one image.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import discord
from discord.ext import commands

from utils.core.prefixes import prefix_for

logger = logging.getLogger("slimey.sobboard")

#: The only reaction this board watches.
SOB_EMOJI = "😭"

DEFAULT_THRESHOLD = 3
MIN_THRESHOLD = 1
MAX_THRESHOLD = 100

#: Embeds cap their description at 4096 characters; leave room for the ellipsis.
CONTENT_LIMIT = 3500

#: Pictures Discord will render as an embed image.
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")

#: Everything else worth linking, because an embed only holds one picture.
MEDIA_SUFFIXES = IMAGE_SUFFIXES + (".mp4", ".mov", ".webm")

#: Links in a message body, e.g. a pasted image or a Tenor/Giphy page.
URL_PATTERN = re.compile(r"https?://[^\s<>()\[\]]+", re.IGNORECASE)

#: These pages are shared as links; Discord's own unfurl holds the real GIF.
GIF_PAGE_HOSTS = ("tenor.com", "giphy.com")

#: A field value caps at 1024 characters, and only a handful of links are useful.
FIELD_LIMIT = 1024
MAX_EXTRA_LINKS = 8

#: Per-server settings keys (see :mod:`utils.core.settings`).
SOB_BOARD_CHANNEL_KEY = "sobboard_channel"
SOB_BOARD_THRESHOLD_KEY = "sobboard_threshold"

#: Which board message belongs to which source message, so a second sob edits
#: the entry instead of posting another one — and keeps doing so after a restart.
CREATE_TABLE = (
    "CREATE TABLE IF NOT EXISTS sobboard_posts ("
    "guild_id INTEGER NOT NULL, "
    "source_channel_id INTEGER NOT NULL, "
    "source_message_id INTEGER NOT NULL, "
    "board_channel_id INTEGER NOT NULL, "
    "board_message_id INTEGER NOT NULL, "
    "PRIMARY KEY (guild_id, source_message_id))"
)


class SobBoard(commands.Cog, name="SobBoard"):
    """Turns messages full of 😭 into entries on a server's sob board."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # One lock per source message: two sobs landing together must not post
        # the same entry twice.
        self._locks: dict[int, asyncio.Lock] = {}
        # Set once the post table is known to exist, so lookups don't retry it.
        self._table_ready = False

    async def cog_load(self) -> None:
        db = self._db()
        if db is None:
            logger.warning("No database available; sob board entries cannot be tracked")
            return
        await self._ensure_table(db)

    async def _ensure_table(self, db: Any) -> None:
        """Create the post table once; without it a message posts twice."""
        if self._table_ready:
            return
        try:
            await db.execute(CREATE_TABLE)
            self._table_ready = True
        except Exception:
            logger.exception("Could not create the sob board table")

    def _db(self) -> Any:
        """The sqlite database the cogs share, exposed by ``bot.db``."""
        return getattr(self.bot, "db", None) or getattr(self.bot, "database", None)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    @staticmethod
    def _settings(bot: commands.Bot) -> Any:
        return getattr(bot, "dash_settings", None)

    def _channel_id(self, guild_id: int) -> int | None:
        settings = self._settings(self.bot)
        if settings is None:
            return None
        value = settings.stored(SOB_BOARD_CHANNEL_KEY, guild_id=guild_id)
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _threshold(self, guild_id: int) -> int:
        settings = self._settings(self.bot)
        if settings is None:
            return DEFAULT_THRESHOLD
        value = settings.stored(SOB_BOARD_THRESHOLD_KEY, guild_id=guild_id)
        try:
            number = int(value)
        except (TypeError, ValueError):
            return DEFAULT_THRESHOLD
        return max(MIN_THRESHOLD, min(MAX_THRESHOLD, number))

    async def _store(self, key: str, value: Any, guild_id: int) -> bool:
        settings = self._settings(self.bot)
        if settings is None:
            return False
        await settings.set_value(key, value, guild_id=guild_id)
        return True

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    @commands.group(
        name="sobboard",
        invoke_without_command=True,
        description="Post messages to a channel once they collect enough 😭 reactions.",
    )
    @commands.guild_only()
    async def sobboard(self, ctx: commands.Context) -> None:
        """Show the current sob board setup."""
        if ctx.invoked_subcommand is not None:
            return
        await ctx.send(embed=await self._status_embed(ctx))

    @sobboard.command(
        name="set",
        aliases=["channel"],
        description="Choose the channel entries are posted to.",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def sobboard_set(
        self, ctx: commands.Context, channel: discord.TextChannel | None = None
    ) -> None:
        if channel is None:
            return await ctx.error(
                "Give me a channel: `!sobboard set #channel`."
            )

        permissions = channel.permissions_for(ctx.guild.me)
        missing = [
            name
            for name, allowed in (
                ("View Channel", permissions.view_channel),
                ("Send Messages", permissions.send_messages),
                ("Embed Links", permissions.embed_links),
            )
            if not allowed
        ]
        if missing:
            return await ctx.error(
                f"I need **{', '.join(missing)}** in {channel.mention} to post there."
            )

        if not await self._store(SOB_BOARD_CHANNEL_KEY, channel.id, ctx.guild.id):
            return await ctx.error("The settings store isn't ready yet — try again in a moment.")

        embed = await self._status_embed(ctx)
        embed.add_field(
            name="Updated", value=f"Entries will now be posted to {channel.mention}.", inline=False
        )
        await ctx.send(embed=embed)

    @sobboard.command(
        name="threshold",
        aliases=["min"],
        description="How many 😭 reactions a message needs before it is posted.",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def sobboard_threshold(
        self, ctx: commands.Context, value: int | None = None
    ) -> None:
        if value is None:
            return await ctx.send(embed=await self._status_embed(ctx))

        if value < MIN_THRESHOLD:
            return await ctx.error(
                f"The threshold has to be at least **{MIN_THRESHOLD}**."
            )
        if value > MAX_THRESHOLD:
            return await ctx.error(
                f"The threshold can't be higher than **{MAX_THRESHOLD}**."
            )

        if not await self._store(SOB_BOARD_THRESHOLD_KEY, value, ctx.guild.id):
            return await ctx.error("The settings store isn't ready yet — try again in a moment.")

        embed = await self._status_embed(ctx)
        embed.add_field(
            name="Updated",
            value=f"A message now needs **{value}** {SOB_EMOJI} to be posted.",
            inline=False,
        )
        await ctx.send(embed=embed)

    async def _status_embed(self, ctx: commands.Context) -> discord.Embed:
        prefix = await prefix_for(ctx)
        guild = ctx.guild
        channel_id = self._channel_id(guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        threshold = self._threshold(guild.id)

        embed = discord.Embed(title="😭 Sob Board", color=discord.Color.gold())
        embed.add_field(
            name="Channel",
            value=channel.mention if channel is not None else "*Not set*",
            inline=True,
        )
        embed.add_field(
            name="Threshold", value=f"{threshold} {SOB_EMOJI}", inline=True
        )
        embed.add_field(
            name="Setup",
            value=(
                f"`{prefix}sobboard set #channel` — where entries go\n"
                f"`{prefix}sobboard threshold 3` — how many sobs it takes"
            ),
            inline=False,
        )
        return embed

    # ------------------------------------------------------------------
    # Reactions
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_raw_reaction_add(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        await self._on_reaction(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        await self._on_reaction(payload)

    async def _on_reaction(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None or str(payload.emoji) != SOB_EMOJI:
            return

        board_channel_id = self._channel_id(payload.guild_id)
        if board_channel_id is None:
            return
        # Sobbing a board entry would otherwise board the board.
        if payload.channel_id == board_channel_id:
            return

        lock = self._locks.setdefault(int(payload.message_id), asyncio.Lock())
        async with lock:
            try:
                await self._refresh(payload, board_channel_id)
            except discord.HTTPException:
                logger.warning(
                    "Could not update the sob board for message %s",
                    payload.message_id,
                    exc_info=True,
                )
            except Exception:
                logger.exception(
                    "Unexpected error updating the sob board for message %s",
                    payload.message_id,
                )

    async def _refresh(
        self, payload: discord.RawReactionActionEvent, board_channel_id: int
    ) -> None:
        """Bring one message's board entry in line with its current sob count."""
        guild_id = int(payload.guild_id)
        message = await self._fetch_message(payload)
        if message is None or message.author.bot:
            return

        board_channel = await self._resolve_channel(board_channel_id)
        if board_channel is None:
            logger.debug("Sob board channel %s is not reachable", board_channel_id)
            return

        count = await self._sob_count(message)
        stored = await self._stored_post(guild_id, message.id)

        if count >= self._threshold(guild_id):
            await self._publish(message, board_channel, count, stored)
        elif stored is not None:
            await self._delete_board_post(*stored)
            await self._forget_post(guild_id, message.id)

    async def _fetch_message(
        self, payload: discord.RawReactionActionEvent
    ) -> discord.Message | None:
        cached = getattr(payload, "cached_message", None)
        if cached is not None:
            return cached

        channel = await self._resolve_channel(payload.channel_id)
        if channel is None:
            return None
        try:
            return await channel.fetch_message(payload.message_id)
        except discord.NotFound:
            return None
        except discord.HTTPException:
            logger.debug(
                "Could not fetch message %s for the sob board", payload.message_id
            )
            return None

    async def _resolve_channel(self, channel_id: int) -> Any:
        channel = self.bot.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(channel_id)
        except discord.HTTPException:
            return None

    @staticmethod
    async def _sob_count(message: discord.Message) -> int:
        """How many people (beyond bots) left a 😭 on ``message``."""
        for reaction in message.reactions:
            if str(reaction.emoji) != SOB_EMOJI:
                continue
            count = 0
            try:
                async for user in reaction.users():
                    if not user.bot:
                        count += 1
            except discord.HTTPException:
                # The reaction list is unavailable: fall back to the raw count.
                return max(0, reaction.count - (1 if reaction.me else 0))
            return count
        return 0

    # ------------------------------------------------------------------
    # Board posts
    # ------------------------------------------------------------------

    @staticmethod
    def _is_image_attachment(attachment: Any) -> bool:
        filename = str(getattr(attachment, "filename", "") or "").lower()
        content_type = str(getattr(attachment, "content_type", "") or "").lower()
        return content_type.startswith("image/") or filename.endswith(IMAGE_SUFFIXES)

    @staticmethod
    def _is_image_url(url: str) -> bool:
        """Whether a link points straight at a picture Discord can display."""
        path = url.split("?", 1)[0].split("#", 1)[0].lower()
        return path.endswith(IMAGE_SUFFIXES)

    @staticmethod
    def _preview_image(embed: Any) -> str | None:
        """The picture Discord unfurled for a link, if the embed holds one.

        Only image embeds and known GIF pages count: copying the image out of
        every preview would put an article's header shot on the board.
        """
        host = urlsplit(str(getattr(embed, "url", "") or "")).hostname or ""
        is_gif_page = any(host == page or host.endswith(f".{page}") for page in GIF_PAGE_HOSTS)
        if getattr(embed, "type", "") not in ("image", "gifv") and not is_gif_page:
            return None
        for part in (getattr(embed, "image", None), getattr(embed, "thumbnail", None)):
            value = getattr(part, "url", None) if part is not None else None
            if value:
                return value
        return None

    def _media(self, message: discord.Message) -> tuple[str | None, list[str]]:
        """The picture to show on the entry, plus links for everything else."""
        images: list[str] = []
        extras: list[str] = []

        for attachment in getattr(message, "attachments", None) or []:
            url = getattr(attachment, "url", None)
            if not url:
                continue
            name = str(getattr(attachment, "filename", "") or "attachment")
            if getattr(attachment, "is_spoiler", False):
                # Showing it inline would spoil it; a plain link stays folded.
                extras.append(f"[spoiler — {name}]({url})")
            elif self._is_image_attachment(attachment):
                images.append(url)
            else:
                extras.append(f"[{name}]({url})")

        # Discord already unfurls image links and Tenor/Giphy pages into
        # ``message.embeds``; reusing that beats fetching the pages ourselves.
        for embed in getattr(message, "embeds", None) or []:
            url = self._preview_image(embed)
            if url:
                images.append(url)

        for url in URL_PATTERN.findall(message.content or ""):
            if self._is_image_url(url):
                images.append(url)
            elif url.split("?", 1)[0].lower().endswith(MEDIA_SUFFIXES):
                extras.append(f"[{url.rsplit('/', 1)[-1]}]({url})")

        # The same picture often arrives twice (as an attachment and as its own
        # unfurled preview), so keep each URL once and in the order found.
        images = list(dict.fromkeys(images))
        extras = [link for link in dict.fromkeys(extras)]
        return (images[0] if images else None), extras + images[1:]

    @staticmethod
    def _attachment_field(links: list[str]) -> str:
        shown = links[:MAX_EXTRA_LINKS]
        value = "\n".join(shown)
        hidden = len(links) - len(shown)
        if hidden:
            value += f"\n*…and {hidden} more*"
        if len(value) > FIELD_LIMIT:
            value = value[: FIELD_LIMIT - 1].rstrip() + "…"
        return value

    def _build_embed(self, message: discord.Message, count: int) -> discord.Embed:
        content = (message.content or "").strip()
        if len(content) > CONTENT_LIMIT:
            content = content[:CONTENT_LIMIT].rstrip() + "…"

        image_url, extra_links = self._media(message)
        embed = discord.Embed(
            colour=discord.Color.gold(),
            description=content or (None if image_url else "*No text content*"),
        )
        embed.set_author(
            name=message.author.display_name,
            icon_url=message.author.display_avatar.url,
        )
        if image_url:
            embed.set_image(url=image_url)
        if extra_links:
            embed.add_field(
                name="Attachments",
                value=self._attachment_field(extra_links),
                inline=False,
            )
        embed.add_field(
            name="Source",
            value=f"[Jump to Message]({message.jump_url})",
            inline=False,
        )
        # A native embed timestamp instead of a ``<t:...>`` tag: Discord only
        # renders those in message/embed bodies, so in the footer it was posted
        # as raw markup. The client shows this one in the reader's local time.
        embed.timestamp = message.created_at
        embed.set_footer(text=f"{SOB_EMOJI} {count} | #{message.channel.name}")
        return embed

    async def _publish(
        self,
        message: discord.Message,
        board_channel: Any,
        count: int,
        stored: tuple[int, int] | None,
    ) -> None:
        embed = self._build_embed(message, count)

        if stored is not None:
            stored_channel_id, stored_message_id = stored
            if stored_channel_id == board_channel.id:
                try:
                    await board_channel.get_partial_message(stored_message_id).edit(
                        embed=embed
                    )
                    return
                except discord.NotFound:
                    # The entry was deleted by hand: post it again below.
                    pass
                except discord.HTTPException:
                    logger.warning(
                        "Could not edit sob board post %s", stored_message_id,
                        exc_info=True,
                    )
                    return
            else:
                # The board moved to another channel; take the old entry down.
                await self._delete_board_post(stored_channel_id, stored_message_id)

        try:
            posted = await board_channel.send(
                embed=embed, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            logger.warning(
                "Could not post message %s to the sob board", message.id, exc_info=True
            )
            return

        await self._remember_post(message, board_channel.id, posted.id)

    async def _delete_board_post(self, channel_id: int, message_id: int) -> None:
        channel = await self._resolve_channel(channel_id)
        if channel is None:
            return
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.debug("Could not delete sob board post %s", message_id)

    # -- storage -------------------------------------------------------

    async def _stored_post(
        self, guild_id: int, message_id: int
    ) -> tuple[int, int] | None:
        db = self._db()
        if db is None:
            return None
        await self._ensure_table(db)
        try:
            rows = await db.execute(
                "SELECT board_channel_id, board_message_id FROM sobboard_posts "
                "WHERE guild_id = ? AND source_message_id = ?;",
                guild_id,
                message_id,
            )
        except Exception:
            logger.exception("Could not read the sob board post table")
            return None
        if not rows:
            return None
        channel_id, board_message_id = rows[0]
        return int(channel_id), int(board_message_id)

    async def _remember_post(
        self, message: discord.Message, board_channel_id: int, board_message_id: int
    ) -> None:
        db = self._db()
        if db is None:
            return
        await self._ensure_table(db)
        try:
            await db.execute(
                "INSERT INTO sobboard_posts (guild_id, source_channel_id, "
                "source_message_id, board_channel_id, board_message_id) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, source_message_id) DO UPDATE SET "
                "board_channel_id = excluded.board_channel_id, "
                "board_message_id = excluded.board_message_id;",
                message.guild.id,
                message.channel.id,
                message.id,
                board_channel_id,
                board_message_id,
            )
        except Exception:
            logger.exception("Could not store the sob board post for %s", message.id)

    async def _forget_post(self, guild_id: int, message_id: int) -> None:
        db = self._db()
        if db is None:
            return
        await self._ensure_table(db)
        try:
            await db.execute(
                "DELETE FROM sobboard_posts "
                "WHERE guild_id = ? AND source_message_id = ?;",
                guild_id,
                message_id,
            )
        except Exception:
            logger.exception("Could not forget the sob board post for %s", message_id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SobBoard(bot))
