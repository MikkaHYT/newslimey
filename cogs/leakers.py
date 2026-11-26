"""Look up Juice WRLD leakers: ``/leaker googly``, ``/leaker bravua``, ...

The juicewrld.io v1 API lists everyone it has on record at ``/leakers`` and
gives each one's songs, holds and hosted group buys at ``/leakers/{slug}``.
This cog turns those answers into a paginated profile. With no name it lists
every leaker, which also makes a useful index of the names and aliases the
command accepts.

    /leaker                 every leaker on record
    /leaker googly          Googly's profile
    /leaker vaultofjuice    the same profile, by alias
    /leaker strives         strives' profile, including hosted group buys

``!postleak`` opens the leak embed builder: a live preview of the card that
will be posted, with controls to edit its title, description, colour and
thumbnail, fill in its ``🎵`` MP3 / WAV / Tagged link buttons (or add free-form
ones), and post it to a channel picked from a dropdown. The footer is always
this server's own icon and name.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from urllib.parse import urlparse

import aiohttp
import discord
from discord.ext import commands

from config import EMBED_COLOR
from utils.cooldown import unified_cooldown
from utils.core.paginator import Paginator

logger = logging.getLogger("discord.client")

JUICEWRLD_API = "https://juicewrld.io/api/v1"
#: How long a list or profile is reused before it is fetched again.
CACHE_TTL = 300.0
#: Pages stop well short of Discord's 4096-character description cap.
PAGE_LIMIT = 3700
#: Long notes are trimmed so one entry cannot dominate a page.
NOTE_LIMIT = 300

#: The profile sections in the order the site presents them. ``leaked`` holds
#: songs directly; ``holds`` and ``heldBefore`` are claims wrapping a song.
_SECTIONS = (
    ("leaked", "Leaked"),
    ("holds", "Currently holds"),
    ("heldBefore", "Previously held"),
)


def _text(value) -> str:
    """A short, single-line string for an API value that may be missing."""
    if value is None:
        return ""
    if isinstance(value, dict):
        value = value.get("text") or value.get("date") or ""
    return " ".join(str(value).split())


def _norm(value) -> str:
    """Normalize a name, slug or alias for matching."""
    return " ".join(
        str(value or "").casefold().replace("-", " ").replace("_", " ").split()
    )


# ---------------------------------------------------------------------------
# Leak embed builder — ``!postleak``
# ---------------------------------------------------------------------------

#: The builder opens on this card; its text, colour and thumbnail stay editable.
LEAK_TITLE = "Info (Lil Water)"
LEAK_DESCRIPTION = "Outsiders (Sessions)"
LEAK_COLOR = 0x2B2D31
LEAK_THUMBNAIL = (
    "https://cdn.discordapp.com/attachments/1537973722898763806/"
    "1575101912544575559/Info_2.png?ex=6b080f77&is=6b06bdf7"
    "&hm=34082424743d8830e646c3699044d2db9346479239a215165f982bc2a499b236&"
)
#: Every leak button label starts with this.
MUSIC_EMOJI = "🎵"
#: The card's one-click buttons — ``(kind, label)`` — one slot each, and only
#: the link is ever editable.
FIXED_LEAK_BUTTONS = (("mp3", "MP3"), ("wav", "WAV"), ("tagged", "Tagged"))
#: One row holds the leak's buttons.
MAX_LEAK_BUTTONS = 5
BUILDER_TIMEOUT = 1200
NOT_AUTHOR = "Only the person who opened this builder can use it."
EMPTY_PREVIEW = (
    "-# Nothing here yet — press **Edit** to add a title and description."
)


def _http_url(value: str | None) -> str | None:
    """A trimmed ``http(s)://`` link, or ``None`` when it isn't one."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return text


def _music_label(value: str | None) -> str:
    """A button label without its leading music emoji, ready to be re-added."""
    label = _text(value)
    while label.startswith(MUSIC_EMOJI):
        label = label[len(MUSIC_EMOJI):].strip()
    return label[:80]


def _parse_hex_color(value: str) -> int | None:
    """``#2B2D31`` (or ``2B2D31``) as an int, or ``None`` when it isn't a colour."""
    raw = (value or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", raw):
        return None
    return int(raw, 16)


@dataclass
class LeakButton:
    """One link button on a leak post; its label never carries the emoji.

    ``kind`` marks one of :data:`FIXED_LEAK_BUTTONS`, which owns a single slot
    and only ever has its link edited; ``None`` is a free-form button.
    """

    label: str
    url: str
    kind: str | None = None


@dataclass
class LeakDraft:
    """The leak embed being built, in the shape it will be posted."""

    title: str = LEAK_TITLE
    description: str = LEAK_DESCRIPTION
    thumbnail_url: str = LEAK_THUMBNAIL
    color: int = LEAK_COLOR
    buttons: list[LeakButton] = field(default_factory=list)
    selected: int | None = None
    channel_id: int | None = None


@dataclass
class LeakSession:
    """One open builder card, and who is allowed to touch it."""

    draft: LeakDraft
    author_id: int
    guild: discord.Guild


def _server_footer(guild: discord.Guild) -> tuple[str, str | None]:
    """The footer every leak carries: this server's own name and icon."""
    name = _text(getattr(guild, "name", "")) or "Server"
    icon = getattr(guild, "icon", None)
    return name[:2048], (str(icon.url) if icon is not None else None)


def _draft_embed(draft: LeakDraft, guild: discord.Guild) -> discord.Embed:
    """The embed exactly as it will be posted."""
    embed = discord.Embed(color=draft.color)
    embed.title = draft.title[:256] or None
    description = draft.description
    if not description and not _has_content(draft):
        description = EMPTY_PREVIEW
    embed.description = description[:4096] or None
    if draft.thumbnail_url:
        embed.set_thumbnail(url=draft.thumbnail_url)
    footer, icon = _server_footer(guild)
    embed.set_footer(text=footer, icon_url=icon)
    return embed


def _button_index(draft: LeakDraft, kind: str) -> int | None:
    """Where the fixed button of ``kind`` sits, or ``None`` when it is absent."""
    for index, button in enumerate(draft.buttons):
        if button.kind == kind:
            return index
    return None


def _has_content(draft: LeakDraft) -> bool:
    """True when the card has enough to survive Discord's empty-embed rule."""
    return bool(draft.title or draft.description or draft.thumbnail_url)


def _leak_buttons(draft: LeakDraft) -> list[discord.ui.Button]:
    """The leak's own link buttons, each labelled with the music emoji."""
    return [
        discord.ui.Button(
            style=discord.ButtonStyle.link,
            url=button.url,
            label=button.label,
            emoji=MUSIC_EMOJI,
            row=0,
        )
        for button in draft.buttons[:MAX_LEAK_BUTTONS]
    ]


def _posted_view(draft: LeakDraft) -> discord.ui.View | None:
    """The view posted under the leak: only its link buttons, nothing else."""
    buttons = _leak_buttons(draft)
    if not buttons:
        return None
    view = discord.ui.View(timeout=None)
    for button in buttons:
        view.add_item(button)
    return view


class _BuilderButton(discord.ui.Button):
    """A builder control that forwards its click to a bound handler."""

    def __init__(self, handler: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction)


class _BuilderSelect(discord.ui.Select):
    """A builder dropdown that forwards its values to a bound handler."""

    def __init__(self, handler: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction, self.values)


class _BuilderChannelSelect(discord.ui.ChannelSelect):
    """The dropdown that picks where the finished leak is posted."""

    def __init__(self, handler: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction, self.values)


async def _commit_builder(
    interaction: discord.Interaction, session: LeakSession
) -> None:
    """Redraw the builder card with the draft's current contents."""
    await interaction.response.edit_message(
        embed=_draft_embed(session.draft, session.guild),
        view=_LeakBuilderView(session),
    )


class _LeakBuilderView(discord.ui.View):
    """The live card: the embed as it will post, plus its editing controls."""

    def __init__(self, session: LeakSession) -> None:
        super().__init__(timeout=BUILDER_TIMEOUT)
        self.session = session
        draft = session.draft
        guild = session.guild

        row = 0
        leak_buttons = _leak_buttons(draft)
        if leak_buttons:
            for button in leak_buttons:
                self.add_item(button)
            row += 1

        if draft.buttons:
            self.add_item(
                _BuilderSelect(
                    self._on_select,
                    row=row,
                    placeholder="🎵 Pick a button, then press Remove…",
                    options=[
                        discord.SelectOption(
                            label=f"{MUSIC_EMOJI} {button.label}"[:100],
                            value=str(index),
                            description=button.url[:100],
                            default=index == draft.selected,
                        )
                        for index, button in enumerate(draft.buttons)
                    ],
                )
            )
            row += 1

        full = len(draft.buttons) >= MAX_LEAK_BUTTONS
        for kind, label in FIXED_LEAK_BUTTONS:
            self.add_item(
                _BuilderButton(
                    partial(self._on_fixed_button, kind=kind, label=label),
                    row=row,
                    style=discord.ButtonStyle.primary,
                    label=label,
                    emoji=MUSIC_EMOJI,
                    disabled=full and _button_index(draft, kind) is None,
                )
            )
        self.add_item(
            _BuilderButton(
                self._on_add_button,
                row=row,
                style=discord.ButtonStyle.primary,
                label="Other",
                emoji=MUSIC_EMOJI,
                disabled=full,
            )
        )
        self.add_item(
            _BuilderButton(
                self._on_remove_button,
                row=row,
                style=discord.ButtonStyle.danger,
                label="Remove",
                emoji="🗑️",
                disabled=draft.selected is None,
            )
        )

        row += 1
        self.add_item(
            _BuilderButton(
                self._on_edit_text,
                row=row,
                style=discord.ButtonStyle.secondary,
                label="Edit",
                emoji="✏️",
            )
        )
        self.add_item(
            _BuilderButton(
                self._on_thumbnail_server,
                row=row,
                style=discord.ButtonStyle.secondary,
                label="Server icon",
                emoji="🖼️",
                disabled=getattr(guild, "icon", None) is None,
            )
        )
        self.add_item(
            _BuilderButton(
                self._on_thumbnail_custom,
                row=row,
                style=discord.ButtonStyle.secondary,
                label="Custom",
                emoji="🔗",
            )
        )
        self.add_item(
            _BuilderButton(
                self._on_send,
                row=row,
                style=discord.ButtonStyle.success,
                label="Send",
                emoji="📤",
            )
        )
        self.add_item(
            _BuilderButton(
                self._on_close,
                row=row,
                style=discord.ButtonStyle.secondary,
                label="Close",
                emoji="✖️",
            )
        )

        row += 1
        target = (
            guild.get_channel_or_thread(draft.channel_id)
            if draft.channel_id
            else None
        )
        self.add_item(
            _BuilderChannelSelect(
                self._on_channel,
                row=row,
                placeholder=(
                    f"📤 Posting in #{target.name} — change it here…"
                    if target is not None
                    else "📤 Choose the channel to post the leak in…"
                ),
                channel_types=[
                    discord.ChannelType.text,
                    discord.ChannelType.news,
                    discord.ChannelType.public_thread,
                ],
                min_values=1,
                max_values=1,
                default_values=(
                    [discord.Object(id=draft.channel_id)]
                    if draft.channel_id
                    else None
                ),
            )
        )

    # -- interaction plumbing ------------------------------------------

    async def _owns(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.session.author_id:
            return True
        await interaction.response.send_message(NOT_AUTHOR, ephemeral=True)
        return False

    async def _selected(self, interaction: discord.Interaction) -> int | None:
        """The picked button's index, or ``None`` after telling the user how."""
        index = self.session.draft.selected
        if index is None or not 0 <= index < len(self.session.draft.buttons):
            await interaction.response.send_message(
                "Pick a button from the dropdown first.", ephemeral=True
            )
            return None
        return index

    # -- editing -------------------------------------------------------

    async def _on_select(
        self, interaction: discord.Interaction, values: list[str]
    ) -> None:
        if not await self._owns(interaction):
            return
        try:
            index = int(values[0])
        except (IndexError, ValueError):
            return
        if not 0 <= index < len(self.session.draft.buttons):
            return
        self.session.draft.selected = index
        await _commit_builder(interaction, self.session)

    async def _on_edit_text(self, interaction: discord.Interaction) -> None:
        if not await self._owns(interaction):
            return
        await interaction.response.send_modal(_LeakTextModal(self.session))

    async def _on_thumbnail_server(self, interaction: discord.Interaction) -> None:
        if not await self._owns(interaction):
            return
        icon = getattr(self.session.guild, "icon", None)
        if icon is None:
            await interaction.response.send_message(
                "This server has no icon to use as the thumbnail.", ephemeral=True
            )
            return
        self.session.draft.thumbnail_url = str(icon.url)
        await _commit_builder(interaction, self.session)

    async def _on_thumbnail_custom(self, interaction: discord.Interaction) -> None:
        if not await self._owns(interaction):
            return
        await interaction.response.send_modal(_LeakThumbnailModal(self.session))

    async def _on_fixed_button(
        self, interaction: discord.Interaction, *, kind: str, label: str
    ) -> None:
        if not await self._owns(interaction):
            return
        await interaction.response.send_modal(
            _LeakFixedButtonModal(self.session, kind, label)
        )

    async def _on_add_button(self, interaction: discord.Interaction) -> None:
        if not await self._owns(interaction):
            return
        await interaction.response.send_modal(_LeakButtonModal(self.session))

    async def _on_remove_button(self, interaction: discord.Interaction) -> None:
        if not await self._owns(interaction):
            return
        index = await self._selected(interaction)
        if index is None:
            return
        self.session.draft.buttons.pop(index)
        self.session.draft.selected = None
        await _commit_builder(interaction, self.session)

    # -- posting -------------------------------------------------------

    async def _on_channel(
        self, interaction: discord.Interaction, values: list[Any]
    ) -> None:
        if not await self._owns(interaction):
            return
        # A channel select hands back a partial channel object, not an id, so
        # the id has to be read off it rather than cast.
        picked = values[0] if values else None
        channel_id = getattr(picked, "id", None)
        if channel_id is None:
            await interaction.response.send_message(
                "I couldn't read that channel — pick it again.", ephemeral=True
            )
            return
        self.session.draft.channel_id = int(channel_id)
        await _commit_builder(interaction, self.session)

    async def _target_channel(self, channel_id: int | None):
        """The chosen channel: from cache, or fetched when the cache lacks it."""
        if not channel_id:
            return None
        guild = self.session.guild
        channel = guild.get_channel_or_thread(channel_id)
        if channel is not None:
            return channel
        try:
            return await guild.fetch_channel(channel_id)
        except discord.HTTPException:
            return None

    async def _on_send(self, interaction: discord.Interaction) -> None:
        if not await self._owns(interaction):
            return
        draft = self.session.draft
        guild = self.session.guild
        if not _has_content(draft):
            await interaction.response.send_message(
                "Add a title, description, or thumbnail before sending.",
                ephemeral=True,
            )
            return

        channel = await self._target_channel(draft.channel_id)
        if channel is None:
            await interaction.response.send_message(
                "Pick the channel to post the leak in from the dropdown.",
                ephemeral=True,
            )
            return

        me = guild.me
        permissions = channel.permissions_for(me) if me is not None else None
        if permissions is not None and (
            not permissions.send_messages or not permissions.embed_links
        ):
            await interaction.response.send_message(
                f"I can't post embeds in {channel.mention}.",
                ephemeral=True,
            )
            return

        try:
            await channel.send(
                embed=_draft_embed(draft, guild), view=_posted_view(draft)
            )
        except discord.HTTPException:
            logger.exception("Could not post the leak embed")
            await interaction.response.send_message(
                "Discord rejected that post — check my permissions there.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            f"✅ Leak posted in {channel.mention}.", ephemeral=True
        )

    async def _on_close(self, interaction: discord.Interaction) -> None:
        if not await self._owns(interaction):
            return
        await interaction.response.edit_message(view=None)


class _LeakTextModal(discord.ui.Modal, title="Edit leak embed"):
    """Edits the embed's title, description and colour."""

    def __init__(self, session: LeakSession) -> None:
        super().__init__(timeout=600)
        self.session = session
        draft = session.draft
        self.title_input = discord.ui.TextInput(
            label="Title", default=draft.title, required=False, max_length=256
        )
        self.description_input = discord.ui.TextInput(
            label="Description",
            style=discord.TextStyle.paragraph,
            default=draft.description,
            required=False,
            max_length=4000,
        )
        self.color_input = discord.ui.TextInput(
            label="Colour (hex)",
            default=f"#{draft.color:06X}",
            placeholder="#2B2D31",
            required=False,
            max_length=7,
        )
        for item in (
            self.title_input,
            self.description_input,
            self.color_input,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        draft = self.session.draft
        color = draft.color
        raw_color = self.color_input.value.strip()
        if raw_color:
            parsed = _parse_hex_color(raw_color)
            if parsed is None:
                await interaction.response.send_message(
                    "❌ That colour isn't a hex colour like `#2B2D31`.",
                    ephemeral=True,
                )
                return
            color = parsed

        draft.title = _text(self.title_input.value)
        draft.description = self.description_input.value.strip()
        draft.color = color
        await _commit_builder(interaction, self.session)


class _LeakThumbnailModal(discord.ui.Modal, title="Leak thumbnail"):
    """Edits the thumbnail, or clears it when the field is left empty."""

    def __init__(self, session: LeakSession) -> None:
        super().__init__(timeout=600)
        self.session = session
        self.url_input = discord.ui.TextInput(
            label="Thumbnail URL (blank to remove)",
            default=session.draft.thumbnail_url,
            required=False,
        )
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.url_input.value.strip()
        url = _http_url(raw)
        if raw and url is None:
            await interaction.response.send_message(
                "❌ The thumbnail needs an `http(s)://` image link.", ephemeral=True
            )
            return
        self.session.draft.thumbnail_url = url or ""
        await _commit_builder(interaction, self.session)


class _LeakFixedButtonModal(discord.ui.Modal):
    """Sets the link of the MP3 / WAV / Tagged button, or clears its slot."""

    def __init__(self, session: LeakSession, kind: str, label: str) -> None:
        super().__init__(timeout=600, title=f"{label} button")
        self.session = session
        self.kind = kind
        self.label_text = label
        index = _button_index(session.draft, kind)
        self.url_input = discord.ui.TextInput(
            label=f"{label} link (blank removes it)",
            default=session.draft.buttons[index].url if index is not None else "",
            placeholder=f"https://example.com/file.{kind}",
            required=False,
            max_length=512,
        )
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        draft = self.session.draft
        raw = self.url_input.value.strip()
        url = _http_url(raw)
        if raw and url is None:
            await interaction.response.send_message(
                "❌ A button needs an `http(s)://` link.", ephemeral=True
            )
            return

        index = _button_index(draft, self.kind)
        if url is None:
            if index is not None:
                draft.buttons.pop(index)
                draft.selected = None
            await _commit_builder(interaction, self.session)
            return

        if index is not None:
            draft.buttons[index].url = url
            draft.selected = index
        elif len(draft.buttons) >= MAX_LEAK_BUTTONS:
            await interaction.response.send_message(
                f"❌ A leak embed holds at most {MAX_LEAK_BUTTONS} buttons.",
                ephemeral=True,
            )
            return
        else:
            draft.buttons.append(
                LeakButton(label=self.label_text, url=url, kind=self.kind)
            )
            draft.selected = len(draft.buttons) - 1
        await _commit_builder(interaction, self.session)


class _LeakButtonModal(discord.ui.Modal, title="Add leak button"):
    """Adds a free-form leak button with its own label and link."""

    def __init__(self, session: LeakSession) -> None:
        super().__init__(timeout=600)
        self.session = session
        self.label_input = discord.ui.TextInput(
            label="Label (music emoji added)",
            placeholder="Session File",
            required=True,
            max_length=80,
        )
        self.url_input = discord.ui.TextInput(
            label="Link",
            placeholder="https://example.com/file.mp3",
            required=True,
            max_length=512,
        )
        self.add_item(self.label_input)
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        draft = self.session.draft
        label = _music_label(self.label_input.value)
        if not label:
            await interaction.response.send_message(
                "❌ Give the button a label.", ephemeral=True
            )
            return
        url = _http_url(self.url_input.value)
        if url is None:
            await interaction.response.send_message(
                "❌ A button needs an `http(s)://` link.", ephemeral=True
            )
            return
        if len(draft.buttons) >= MAX_LEAK_BUTTONS:
            await interaction.response.send_message(
                f"❌ A leak embed holds at most {MAX_LEAK_BUTTONS} buttons.",
                ephemeral=True,
            )
            return

        draft.buttons.append(LeakButton(label=label, url=url))
        draft.selected = len(draft.buttons) - 1
        await _commit_builder(interaction, self.session)


class Leaker(commands.Cog, name="Leaker"):
    """Juice WRLD leaker profiles from the juicewrld.io catalogue."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None
        self._leakers: tuple[float, list[dict]] | None = None
        self._profiles: dict[str, tuple[float, dict]] = {}

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "SlimeyMusicHub/1.0"},
            timeout=aiohttp.ClientTimeout(total=20),
        )

    async def cog_unload(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def _get(self, path: str, params: dict | None = None):
        if self.session is None:
            return None
        try:
            async with self.session.get(JUICEWRLD_API + path, params=params) as response:
                if response.status != 200:
                    return None
                return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def fetch_leakers(self, *, force: bool = False) -> list[dict]:
        """Every leaker on record, cached for a few minutes."""
        if not force and self._leakers and time.time() - self._leakers[0] < CACHE_TTL:
            return self._leakers[1]

        data = await self._get("/leakers", {"limit": 100})
        rows = data.get("data") if isinstance(data, dict) else None
        leakers = [row for row in rows or [] if isinstance(row, dict)]
        if leakers:
            self._leakers = (time.time(), leakers)
        return leakers

    async def fetch_profile(self, slug: str, *, force: bool = False) -> dict | None:
        """One leaker, with the songs and group buys behind the counts."""
        cached = self._profiles.get(slug)
        if not force and cached and time.time() - cached[0] < CACHE_TTL:
            return cached[1]

        data = await self._get(f"/leakers/{slug}")
        profile = data.get("data") if isinstance(data, dict) else None
        if not isinstance(profile, dict):
            return None
        self._profiles[slug] = (time.time(), profile)
        return profile

    @staticmethod
    def resolve(query: str, leakers: list[dict]) -> dict | None:
        """Match a slug, name or alias; then fall back to a partial match."""
        wanted = _norm(query)
        if not wanted:
            return None

        for leaker in leakers:
            names = [leaker.get("slug"), leaker.get("name"), *(leaker.get("aliases") or [])]
            if wanted in {_norm(name) for name in names}:
                return leaker

        for leaker in leakers:
            names = [leaker.get("slug"), leaker.get("name"), *(leaker.get("aliases") or [])]
            if any(wanted in _norm(name) for name in names):
                return leaker
        return None

    @staticmethod
    def _song_line(song: dict, *, when: str = "", note: str = "", kind: str = "") -> str:
        """One song as a compact two-line bullet."""
        title = _text(song.get("title")) or "Unknown song"
        title = title[:180]
        bits = []
        era = _text(song.get("era"))
        if era:
            bits.append(f"`{era}`")
        status = _text(song.get("status"))
        if status:
            bits.append(status.title())
        version = _text(song.get("versionLabel"))
        if version:
            bits.append(version[:90])
        if kind:
            bits.append(kind)
        detail = " · ".join(bit for bit in bits if bit)
        extras = " · ".join(part for part in (when, note) if part)
        line = f"• **{title}**"
        if detail:
            line += f" — {detail}"
        if extras:
            line += f"\n-# {extras}"
        return line

    def _song_section(self, profile: dict, section: str) -> list[str]:
        songs = (profile.get("songs") or {}).get(section) or []
        lines: list[str] = []
        for item in songs:
            if not isinstance(item, dict):
                continue
            if section == "leaked":
                song = item
                claim = {}
            else:
                song = item.get("song") or {}
                claim = item
            if not isinstance(song, dict):
                continue

            when = ""
            note = ""
            if section == "leaked":
                surfaced = _text((song.get("dates") or {}).get("surfaced"))
                if surfaced:
                    when = f"surfaced {surfaced}"
            elif section == "holds":
                since = _text(claim.get("since"))
                if since:
                    when = f"held since {since}"
                note = _text(claim.get("note"))
            else:
                until = _text(claim.get("until")) or _text(claim.get("ended"))
                if until:
                    when = f"held until {until}"
                else:
                    surfaced = _text((song.get("dates") or {}).get("surfaced"))
                    if surfaced:
                        when = f"surfaced {surfaced}"
                note = _text(claim.get("note"))

            note = note[:NOTE_LIMIT]
            kind = ""
            if _text(claim.get("kind")) == "session":
                kind = "Session"
            elif claim.get("wholeSong"):
                kind = "Whole song"
            lines.append(self._song_line(song, when=when, note=note, kind=kind))
        return lines

    @staticmethod
    def _group_buy_line(buy: dict) -> str:
        title = _text(buy.get("title")) or "Unknown group buy"
        bits = []
        era = _text(buy.get("era"))
        if era:
            bits.append(f"`{era}`")
        outcome = _text(buy.get("outcomeLabel")) or _text(buy.get("outcome"))
        if outcome:
            bits.append(outcome)
        price = _text(buy.get("priceText"))
        if price:
            bits.append(price)
        start = _text(buy.get("start"))
        end = _text(buy.get("end"))
        if start and end:
            bits.append(f"{start} → {end}")
        elif start:
            bits.append(start)
        detail = " · ".join(bit for bit in bits if bit)
        note = _text(buy.get("note"))[:NOTE_LIMIT]
        line = f"• **{title[:180]}**"
        if detail:
            line += f" — {detail}"
        if note:
            line += f"\n-# {note}"
        return line

    def build_embeds(self, profile: dict) -> list[discord.Embed]:
        """A paginated profile: bio and counts first, then songs and buys."""
        name = _text(profile.get("name")) or _text(profile.get("slug")) or "Leaker"
        url = _text(profile.get("url")) or None
        aliases = [
            _text(alias) for alias in (profile.get("aliases") or []) if _text(alias)
        ]

        intro: list[str] = []
        bio = _text(profile.get("bio"))
        if bio:
            intro.append(f"-# {bio[:900]}")
        if aliases:
            intro.append(f"-# Also known as: {', '.join(aliases)}")
        intro.append(
            " · ".join(
                (
                    f"**Leaked:** {int(profile.get('leaked') or 0)}",
                    f"**Holds:** {int(profile.get('holds') or 0)}",
                    f"**Held before:** {int(profile.get('heldBefore') or 0)}",
                    f"**Group buys hosted:** {len(profile.get('groupBuys') or [])}",
                )
            )
        )
        intro_text = "\n".join(intro)

        # Keep each entry a separate block so pagination can split a long
        # section (one leaker has well over a hundred previously-held songs).
        # The header travels with the first entry, never alone at a page edge.
        blocks: list[str] = []
        for key, label in _SECTIONS:
            lines = self._song_section(profile, key)
            if not lines:
                continue
            blocks.append(f"**{label} ({len(lines)})**\n{lines[0]}")
            blocks.extend(lines[1:])

        buys = [
            buy
            for buy in (profile.get("groupBuys") or [])
            if isinstance(buy, dict)
        ]
        if buys:
            lines = [self._group_buy_line(buy) for buy in buys]
            blocks.append(f"**Group buys hosted ({len(buys)})**\n{lines[0]}")
            blocks.extend(lines[1:])

        if not blocks:
            blocks.append("No songs or group buys are recorded for this leaker.")

        pages: list[str] = []
        current = intro_text
        for block in blocks:
            addition = ("\n\n" if current else "") + block
            if current and len(current) + len(addition) > PAGE_LIMIT:
                pages.append(current)
                current = block
            else:
                current += addition
        if current:
            pages.append(current)
        if not pages:
            pages = [intro_text or "No profile information is available."]

        total = len(pages)
        embeds: list[discord.Embed] = []
        for index, description in enumerate(pages):
            embed = discord.Embed(
                title=f"🕵️ {name}" + (" (cont.)" if index else ""),
                url=url,
                description=description[:4096],
                color=EMBED_COLOR,
            )
            embed.set_footer(
                text=f"Page {index + 1}/{total} · juicewrld.io/leakers"
            )
            embeds.append(embed)
        return embeds

    @commands.hybrid_command(
        name="leaker",
        aliases=["leakers"],
        description="Look up a Juice WRLD leaker",
    )
    @commands.guild_only()
    @unified_cooldown(10)
    async def leaker(self, ctx: commands.Context, *, query: str = None) -> None:
        """Show a leaker's profile, or every leaker when no name is given."""
        async with ctx.typing():
            leakers = await self.fetch_leakers()

        if not query or not query.strip():
            if not leakers:
                await ctx.reply("I couldn't reach the leaker list right now.")
                return
            lines = []
            for leaker in leakers:
                name = _text(leaker.get("name")) or "Unknown"
                slug = _text(leaker.get("slug"))
                line = f"• **{name}** (`{slug}`)"
                line += (
                    f" — {int(leaker.get('leaked') or 0)} leaked"
                    f" · {int(leaker.get('holds') or 0)} holds"
                    f" · {int(leaker.get('heldBefore') or 0)} held before"
                )
                aliases = [
                    _text(alias)
                    for alias in (leaker.get("aliases") or [])
                    if _text(alias)
                ]
                if aliases:
                    line += f"\n-# Also known as: {', '.join(aliases)}"
                lines.append(line)
            embed = discord.Embed(
                title="🕵️ Juice WRLD leakers",
                description="\n".join(lines)[:4096],
                color=EMBED_COLOR,
            )
            embed.set_footer(
                text="Try /leaker googly · /leaker bravua · /leaker strives"
            )
            await ctx.reply(embed=embed)
            return

        leaker = self.resolve(query, leakers)
        if leaker is None:
            names = ", ".join(
                f"`{_text(row.get('name')) or _text(row.get('slug'))}`"
                for row in leakers
            )
            await ctx.reply(
                f"I don't know a leaker called `{query.strip()}`. "
                f"Run `/leaker` to see everyone{': ' + names if names else '.'}"
            )
            return

        slug = _text(leaker.get("slug"))
        async with ctx.typing():
            profile = await self.fetch_profile(slug)
        if profile is None:
            # The cached list can outlive a renamed or removed profile.
            profile = await self.fetch_profile(slug, force=True)
        if profile is None:
            await ctx.reply(
                f"I couldn't load **{_text(leaker.get('name')) or slug}**'s profile right now."
            )
            return

        paginator = Paginator(
            self.bot, self.build_embeds(profile), ctx, invoker=ctx.author.id
        )
        await paginator.start()

    # ------------------------------------------------------------------
    # Leak embed builder
    # ------------------------------------------------------------------

    @commands.command(name="postleak")
    @commands.guild_only()
    @commands.check_any(
        commands.is_owner(), commands.has_permissions(manage_guild=True)
    )
    async def postleak(self, ctx: commands.Context) -> None:
        """Open the leak embed builder, then post it to a picked channel."""
        session = LeakSession(
            draft=LeakDraft(channel_id=ctx.channel.id),
            author_id=ctx.author.id,
            guild=ctx.guild,
        )
        await ctx.send(
            embed=_draft_embed(session.draft, session.guild),
            view=_LeakBuilderView(session),
        )

    @postleak.error
    async def postleak_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, commands.NoPrivateMessage):
            await ctx.reply("Run the leak builder inside a server.")
            return
        if isinstance(error, commands.CheckAnyFailure):
            await ctx.reply(
                "You need the **Manage Server** permission to build leak posts."
            )
            return
        logger.exception("[postleak] Unhandled error: %s", error)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Leaker(bot))
