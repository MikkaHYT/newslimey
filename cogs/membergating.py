"""Manual approval gate for small servers.

Discord reviews a bot by hand once it serves enough members, so this cog keeps
small servers out of that count unless the owner lets them in by name:

* every server the bot joins is measured against a member minimum (100 to
  start with),
* a server below the minimum is sent a card telling its members to DM the bot
  owner, and the bot then leaves,
* the owner approves individual server ids with `,membergating`, which exempts
  them from every check here,
* servers at or above the minimum are never warned and never removed,
* both cards (the warning and the farewell) can be rewritten from the panel,
  with ``{server}``, ``{server_id}``, ``{members}``, ``{threshold}`` and
  ``{owner}`` filled in per server.

The settings live in ``bot_settings`` under the ``MEMBER_GATING_*`` keys, so
they survive restarts without a migration. ``,serving`` shows what the gate is
protecting: the member total and the largest servers.
"""

from __future__ import annotations

import asyncio
import logging
import re

import discord
from discord.ext import commands

from config import EMBED_COLORS
from utils.core.settings import (
    MEMBER_GATING_APPROVED_KEY,
    MEMBER_GATING_KEY,
    MEMBER_GATING_LEAVE_EMBED_KEY,
    MEMBER_GATING_THRESHOLD_KEY,
    MEMBER_GATING_WARN_EMBED_KEY,
)

logger = logging.getLogger("slimey.membergating")

#: Servers smaller than this are gated unless the owner approves them.
DEFAULT_THRESHOLD = 100

#: Channel names worth trying first, in the order the notice looks for them.
#: The first one that exists and accepts a message wins.
CHANNEL_PREFERENCE = (
    "general",
    "chat",
    "main",
    "main-chat",
    "general-chat",
    "announcements",
    "alerts",
    "important",
)

#: Seconds the warning stays up before the bot leaves, so whoever reads it has
#: a moment to act. The card is pointless if the bot vanishes in the same tick.
LEAVE_AFTER_WARNING = 5.0

#: Pause between two servers during a sweep, to stay polite with the REST API.
SWEEP_PAUSE = 0.5

#: How many servers the panels list by name before trimming.
LISTED_SERVERS = 10

#: The card a gated server gets before the bot leaves. ``{server}``,
#: ``{server_id}``, ``{members}``, ``{threshold}`` and ``{owner}`` are filled in
#: per server; the panel can replace any of these lines.
DEFAULT_WARN_EMBED = {
    "title": "👋 This bot needs manual approval to stay here",
    "description": (
        "**{server}** has a member count of **{members}**, and this bot only "
        "serves servers with **{threshold}** or more automatically.\n\n"
        "**To gain access:** DM <@217389696043450368> (mikk.a) and ask for manual approval for this "
        "server. Once it is approved the bot stops removing itself and every "
        "command works.\n\n"
        "Without that approval the bot leaves this server after posting this "
        "message."
    ),
    "color": "warning",
}

#: The farewell card posted in the same channel immediately before leaving.
DEFAULT_LEAVE_EMBED = {
    "title": "🚪 Leaving this server",
    "description": (
        "The bot is leaving **{server}** now, because it hasn't been approved "
        "for a server with **{members}** of the **{threshold}** members needed "
        "to stay automatically.\n\n"
        "DM <@217389696043450368> (mikk.a) with this server's ID (`{server_id}`) to have it approved — "
        "once it is, add the bot back and it will stay."
    ),
    "color": "error",
}

EMBED_FIELDS = ("title", "description", "color")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def normalize_channel_name(name: str) -> str:
    """Fold ``Main Chat`` and ``main-chat`` onto the same slot."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def member_count(guild: discord.Guild) -> int:
    """The server's size as Discord reports it."""
    return int(guild.member_count or len(guild.members))


def can_post(channel: discord.abc.GuildChannel, me: object) -> bool:
    """Whether the bot may put a normal message in *channel*."""
    if me is None:
        return False
    try:
        perms = channel.permissions_for(me)  # type: ignore[arg-type]
    except (TypeError, AttributeError):
        return False
    return bool(perms.view_channel and perms.send_messages)


def notice_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """Pick the channel the warning card goes in.

    The preferred names first, in :data:`CHANNEL_PREFERENCE` order, then the
    first text channel the bot can post in, so a server with none of those
    names still finds out why the bot is leaving.
    """
    me = guild.me
    if me is None:
        return None

    by_name: dict[str, discord.TextChannel] = {}
    for channel in guild.text_channels:
        if can_post(channel, me):
            by_name.setdefault(normalize_channel_name(channel.name), channel)

    for wanted in CHANNEL_PREFERENCE:
        found = by_name.get(wanted)
        if found is not None:
            return found

    for channel in guild.text_channels:
        if can_post(channel, me):
            return channel
    return None


def parse_guild_id(raw: str) -> int | None:
    """Read a bare or ``<#``-free server id out of whatever was pasted."""
    token = (raw or "").strip().strip("<>").strip()
    if token.isdigit() and 15 <= len(token) <= 21:
        return int(token)
    return None


def parse_colour(raw: str, fallback: int) -> int:
    """Read ``#rrggbb``, ``0xrrggbb`` or an ``EMBED_COLORS`` name.

    Falls back to *fallback* for anything unreadable, so a typo in the colour
    box never stops the bot from posting the card.
    """
    token = str(raw or "").strip().lower()
    if not token:
        return fallback
    named = EMBED_COLORS.get(token) if isinstance(EMBED_COLORS, dict) else None
    if isinstance(named, int):
        return named
    if token.startswith("#"):
        token = token[1:]
    elif token.startswith("0x"):
        token = token[2:]
    try:
        return int(token, 16) & 0xFFFFFF
    except ValueError:
        return fallback


class _Placeholders(dict):
    """Leaves an unknown ``{name}`` in the text instead of raising."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def fill_placeholders(template: str, values: dict[str, str]) -> str:
    """Substitute ``{server}``-style names into a customised embed line."""
    try:
        return str(template).format_map(_Placeholders(values))
    except (ValueError, IndexError, KeyError, AttributeError):
        return str(template)


# ---------------------------------------------------------------------------
# The cog
# ---------------------------------------------------------------------------
class MemberGating(commands.Cog, name="MemberGating"):
    """Warns and removes servers below the member minimum."""

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        self.bot = bot
        self._owner_mention: str | None = None
        self._sweep_lock = asyncio.Lock()

    # -- settings ---------------------------------------------------------
    @property
    def settings(self):
        return getattr(self.bot, "dash_settings", None)

    def enabled(self) -> bool:
        """Whether the gate is switched on."""
        settings = self.settings
        return bool(settings is not None and settings.flag(MEMBER_GATING_KEY))

    def threshold(self) -> int:
        """The member minimum, falling back to the built-in default."""
        settings = self.settings
        raw = settings.stored(MEMBER_GATING_THRESHOLD_KEY) if settings else None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_THRESHOLD
        return value if value > 0 else DEFAULT_THRESHOLD

    def approved_ids(self) -> set[int]:
        """Guild ids the owner let through by hand."""
        settings = self.settings
        raw = settings.stored(MEMBER_GATING_APPROVED_KEY) if settings else None
        ids: set[int] = set()
        if isinstance(raw, (list, tuple, set)):
            for value in raw:
                try:
                    ids.add(int(value))
                except (TypeError, ValueError):
                    continue
        return ids

    def is_approved(self, guild_id: int) -> bool:
        return int(guild_id) in self.approved_ids()

    def _require_settings(self):
        settings = self.settings
        if settings is None:
            raise RuntimeError("the settings store isn't ready yet")
        return settings

    async def set_enabled(self, value: bool) -> None:
        await self._require_settings().set_flag(MEMBER_GATING_KEY, bool(value))

    async def set_threshold(self, value: int) -> None:
        await self._require_settings().set_value(
            MEMBER_GATING_THRESHOLD_KEY, int(value)
        )

    async def approve(self, guild_id: int) -> bool:
        """Let *guild_id* through for good. False if it already was."""
        guild_id = int(guild_id)
        ids = self.approved_ids()
        if guild_id in ids:
            return False
        ids.add(guild_id)
        await self._require_settings().set_value(
            MEMBER_GATING_APPROVED_KEY, sorted(ids)
        )
        return True

    async def revoke(self, guild_id: int) -> bool:
        """Take *guild_id* back off the approved list. False if it wasn't on it."""
        guild_id = int(guild_id)
        ids = self.approved_ids()
        if guild_id not in ids:
            return False
        ids.discard(guild_id)
        await self._require_settings().set_value(
            MEMBER_GATING_APPROVED_KEY, sorted(ids)
        )
        return True

    # -- who is gated -----------------------------------------------------
    def is_small(self, guild: discord.Guild) -> bool:
        """Whether *guild* is an unapproved server below the minimum."""
        return (
            guild.id not in self.approved_ids()
            and member_count(guild) < self.threshold()
        )

    def small_guilds(self) -> list[discord.Guild]:
        """Every unapproved server the bot is in below the minimum."""
        return [guild for guild in self.bot.guilds if self.is_small(guild)]

    # -- the warning ------------------------------------------------------
    async def owner_mention(self) -> str:
        """How members are told to reach the owner. Resolved once per process."""
        if self._owner_mention is not None:
            return self._owner_mention

        ids: list[int] = []
        try:
            info = await self.bot.application_info()
        except Exception as error:  # noqa: BLE001 - any failure just means "no name"
            logger.debug("Could not resolve the bot owner: %s", error)
        else:
            team = getattr(info, "team", None)
            if team is not None:
                ids = [member.id for member in team.members]
            elif getattr(info, "owner", None) is not None:
                ids = [info.owner.id]

        self._owner_mention = (
            " or ".join(f"<@{user_id}>" for user_id in ids[:2])
            if ids
            else "the bot owner"
        )
        return self._owner_mention

    # -- the two cards ----------------------------------------------------
    @staticmethod
    def embed_key(kind: str) -> str:
        return (
            MEMBER_GATING_WARN_EMBED_KEY
            if kind == "warn"
            else MEMBER_GATING_LEAVE_EMBED_KEY
        )

    @staticmethod
    def default_spec(kind: str) -> dict[str, str]:
        """The built-in title/description/colour for one card."""
        return dict(DEFAULT_WARN_EMBED if kind == "warn" else DEFAULT_LEAVE_EMBED)

    def embed_spec(self, kind: str) -> dict[str, str]:
        """Title/description/colour for one card, customised fields applied."""
        spec = self.default_spec(kind)
        settings = self.settings
        raw = settings.stored(self.embed_key(kind)) if settings else None
        if isinstance(raw, dict):
            for field in EMBED_FIELDS:
                value = raw.get(field)
                if isinstance(value, str) and value.strip():
                    spec[field] = value
        return spec

    async def set_embed(self, kind: str, overrides: dict[str, str]) -> None:
        """Store the custom card text. Empty fields fall back to the default."""
        cleaned = {
            field: str(value).strip()
            for field, value in overrides.items()
            if field in EMBED_FIELDS
            and isinstance(value, str)
            and value.strip()
        }
        await self._require_settings().set_value(
            self.embed_key(kind), cleaned or None
        )

    async def render_embed(
        self, kind: str, guild: discord.Guild, *, owner: str | None = None
    ) -> discord.Embed:
        """Build the warning or farewell card for *guild*."""
        spec = self.embed_spec(kind)
        default = self.default_spec(kind)
        size = member_count(guild)
        threshold = self.threshold()
        values = {
            "server": discord.utils.escape_markdown(guild.name),
            "server_id": str(guild.id),
            "members": f"{size:,}",
            "threshold": f"{threshold:,}",
            "owner": owner or await self.owner_mention(),
        }
        embed = discord.Embed(
            title=fill_placeholders(spec["title"], values)[:256],
            description=fill_placeholders(spec["description"], values)[:4096],
            color=discord.Color(
                parse_colour(spec.get("color"), parse_colour(default["color"], 0x5865F2))
            ),
            timestamp=discord.utils.utcnow(),
        )
        if kind == "warn":
            embed.add_field(name="Server", value=f"`{guild.id}`", inline=True)
            embed.add_field(
                name="Members", value=f"{size:,} / {threshold:,}", inline=True
            )
            embed.set_footer(
                text=(
                    "Servers below the minimum are not added to this bot's "
                    "serving count."
                )
            )
        return embed

    async def send_warning(self, guild: discord.Guild) -> bool:
        """Post the card in *guild*. False when there is nowhere to post it."""
        channel = notice_channel(guild)
        if channel is None:
            logger.info(
                "No channel to warn %s (%s) in; it has nothing I can post to",
                guild.name,
                guild.id,
            )
            return False
        try:
            await channel.send(
                embed=await self.render_embed(
                    "warn", guild, owner=await self.owner_mention()
                )
            )
            return True
        except discord.HTTPException as error:
            logger.warning(
                "Could not warn %s (%s): %s", guild.name, guild.id, error
            )
            return False

    async def send_leave_card(self, guild: discord.Guild) -> bool:
        """Post the farewell card. False when there is nowhere to post it."""
        channel = notice_channel(guild)
        if channel is None:
            return False
        try:
            await channel.send(
                embed=await self.render_embed(
                    "leave", guild, owner=await self.owner_mention()
                )
            )
            return True
        except discord.HTTPException as error:
            logger.warning(
                "Could not post the leave card in %s (%s): %s",
                guild.name,
                guild.id,
                error,
            )
            return False

    async def remove_guild(self, guild: discord.Guild, *, warn: bool = True) -> bool:
        """Leave *guild*, optionally after warning it. False if it stayed."""
        if warn:
            await self.send_warning(guild)
            await asyncio.sleep(LEAVE_AFTER_WARNING)
            # The owner may have approved it while the card was up.
            if self.is_approved(guild.id):
                logger.info(
                    "%s (%s) was approved while its warning was up; staying",
                    guild.name,
                    guild.id,
                )
                return False
            # Farewell in the same channel, then out.
            await self.send_leave_card(guild)
        try:
            await guild.leave()
        except discord.HTTPException as error:
            logger.warning(
                "Could not leave %s (%s): %s", guild.name, guild.id, error
            )
            return False
        logger.info(
            "Left %s (%s): %s members, below the %s minimum",
            guild.name,
            guild.id,
            member_count(guild),
            self.threshold(),
        )
        return True

    async def sweep(self, *, leave: bool) -> tuple[int, int]:
        """Warn every unapproved small server, and optionally leave them.

        Stops early if the gate is switched off mid-run, so a panicking owner
        never has to watch the rest of the queue go.
        """
        async with self._sweep_lock:
            targets = self.small_guilds()
            # A sweep is an explicit press of a button, so it runs whether the
            # automatic gate is on or off. Only the owner switching the gate
            # off *while* it runs stops the rest of the queue.
            started_enabled = self.enabled()
            warned = 0
            left = 0
            for guild in targets:
                if started_enabled and not self.enabled():
                    logger.info(
                        "Member gating was switched off mid-sweep; stopping"
                    )
                    break
                if self.is_approved(guild.id):
                    continue
                if await self.send_warning(guild):
                    warned += 1
                if leave and await self.remove_guild(guild, warn=False):
                    left += 1
                await asyncio.sleep(SWEEP_PAUSE)
            return warned, left

    # -- the join gate ----------------------------------------------------
    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Warn a too-small server, then leave it — unless it is approved."""
        if not self.enabled():
            return
        if not self.is_small(guild):
            logger.info(
                "Joined %s (%s) with %s members; above the gate",
                guild.name,
                guild.id,
                member_count(guild),
            )
            return
        logger.info(
            "Joined gated server %s (%s) with %s members; warning then leaving",
            guild.name,
            guild.id,
            member_count(guild),
        )
        await self.remove_guild(guild, warn=True)

    # -- commands ---------------------------------------------------------
    @commands.command(
        name="membergating",
        aliases=("membergate", "gating"),
        help="Warn, approve or remove the servers below the member minimum.",
    )
    @commands.is_owner()
    async def membergating(self, ctx: commands.Context) -> None:
        """Open the member-gating panel (bot admins only)."""
        view = GatingMenu(self, ctx.author.id)
        view.message = await ctx.send(embed=self.menu_embed(), view=view)

    @commands.command(
        name="serving",
        aliases=("reach", "audience"),
        help="How many members and servers the bot serves, and the biggest ones.",
    )
    @commands.is_owner()
    async def serving(self, ctx: commands.Context) -> None:
        """Show the members served and the top servers (bot admins only)."""
        await ctx.send(embed=self.reach_embed())

    # -- panels -----------------------------------------------------------
    def _label(self, guild: discord.Guild) -> str:
        name = discord.utils.escape_markdown(guild.name)[:60]
        return f"{name} (`{guild.id}`)"

    def menu_embed(self) -> discord.Embed:
        threshold = self.threshold()
        approved = self.approved_ids()
        small = self.small_guilds()
        on = self.enabled()

        embed = discord.Embed(
            title="🚪 Member gating",
            description=(
                "Keeps the bot out of servers below the member minimum until "
                "you approve them by hand.\n"
                + (
                    "✅ **Gating is ON** — new servers below the minimum are "
                    "warned, then removed."
                    if on
                    else "❌ **Gating is OFF** — nothing is warned and nothing "
                    "is removed."
                )
            ),
            color=discord.Color(
                EMBED_COLORS["success"] if on else EMBED_COLORS["neutral"]
            ),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="Minimum members",
            value=(
                f"**{threshold:,}**\n"
                "-# Servers at or above this are never warned or removed."
            ),
            inline=True,
        )
        embed.add_field(
            name="Below the minimum",
            value=(
                f"**{len(small):,}** unapproved"
                f"\n-# {len(approved):,} approved server(s) exempt."
            ),
            inline=True,
        )

        if approved:
            listed = []
            for guild_id in sorted(approved)[:LISTED_SERVERS]:
                guild = self.bot.get_guild(guild_id)
                listed.append(f"• {self._label(guild) if guild else f'`{guild_id}`'}")
            if len(approved) > LISTED_SERVERS:
                listed.append(f"…and {len(approved) - LISTED_SERVERS:,} more")
            embed.add_field(
                name="✅ Approved servers",
                value="\n".join(listed),
                inline=False,
            )
        else:
            embed.add_field(
                name="✅ Approved servers",
                value="None yet — approve one with the button below.",
                inline=False,
            )

        embed.add_field(
            name="Buttons",
            value=(
                "**Turn gating on/off** — whether new small servers are removed.\n"
                "**Warn small servers** — post the approval card, keep them for now.\n"
                "**Leave small servers** — warn, then leave every unapproved one.\n"
                "**Minimum members** — change how small is small.\n"
                "**Approve / unapprove** — let one server through for good.\n"
                "**Warn embed / Leave embed** — rewrite the two cards. "
                "`{server}`, `{server_id}`, `{members}`, `{threshold}` and "
                "`{owner}` are filled in per server; a blank box restores the "
                "default.\n"
                "**Preview embeds** — see both cards as this server would."
            ),
            inline=False,
        )
        embed.set_footer(text="Bot admins only · the panel stays usable for 10 minutes")
        return embed

    def reach_embed(self) -> discord.Embed:
        """Members served and the biggest servers, for `,serving`."""
        guilds = sorted(
            self.bot.guilds,
            key=lambda guild: (member_count(guild), guild.name.lower()),
            reverse=True,
        )
        total = sum(member_count(guild) for guild in guilds)
        threshold = self.threshold()
        approved = self.approved_ids()
        unique_humans = len(
            {
                member.id
                for guild in self.bot.guilds
                for member in guild.members
                if not member.bot
            }
        )

        embed = discord.Embed(
            title="📊 Members served",
            color=discord.Color(EMBED_COLORS["info"]),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Servers", value=f"**{len(guilds):,}**", inline=True)
        embed.add_field(
            name="Members served",
            value=f"**{total:,}**\n-# sum of every server's member count",
            inline=True,
        )
        embed.add_field(
            name="Unique humans",
            value=f"**{unique_humans:,}**\n-# counted once across servers",
            inline=True,
        )

        if guilds:
            lines = []
            for index, guild in enumerate(guilds[:LISTED_SERVERS], start=1):
                size = member_count(guild)
                if guild.id in approved:
                    state = "✅ approved"
                elif size < threshold:
                    state = f"⚠️ below {threshold:,}"
                else:
                    state = "—"
                lines.append(
                    f"**{index}.** {discord.utils.escape_markdown(guild.name)[:45]} "
                    f"— **{size:,}** · {state}"
                )
            if len(guilds) > LISTED_SERVERS:
                lines.append(f"-# …and {len(guilds) - LISTED_SERVERS:,} more servers")
        else:
            lines = ["The bot is in no servers."]

        embed.add_field(name="Top servers", value="\n".join(lines), inline=False)
        embed.set_footer(
            text=(
                f"Gating {'ON' if self.enabled() else 'OFF'} · "
                f"{threshold:,} member minimum · "
                f"{len(self.small_guilds()):,} unapproved server(s) below it"
            )
        )
        return embed


# ---------------------------------------------------------------------------
# The panel
# ---------------------------------------------------------------------------
class GatingMenu(discord.ui.View):
    """The `,membergating` control panel."""

    def __init__(self, cog: MemberGating, author_id: int) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.author_id = author_id
        self.message: discord.Message | None = None
        self._sync_toggle()

    def _sync_toggle(self) -> None:
        if self.cog.enabled():
            self.toggle.label = "Turn gating off"
            self.toggle.style = discord.ButtonStyle.danger
        else:
            self.toggle.label = "Turn gating on"
            self.toggle.style = discord.ButtonStyle.success

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the bot admin who opened this panel can use it.",
                ephemeral=True,
            )
            return False
        return True

    async def refresh(self, interaction: discord.Interaction) -> None:
        self._sync_toggle()
        await interaction.response.edit_message(
            embed=self.cog.menu_embed(), view=self
        )

    async def refresh_message(self) -> None:
        if self.message is None:
            return
        self._sync_toggle()
        try:
            await self.message.edit(embed=self.cog.menu_embed(), view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Turn gating on", style=discord.ButtonStyle.success, row=0)
    async def toggle(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await self.cog.set_enabled(not self.cog.enabled())
        except RuntimeError:
            await interaction.response.send_message(
                "The settings store isn't ready yet — try again.", ephemeral=True
            )
            return
        await self.refresh(interaction)

    @discord.ui.button(
        label="Warn small servers", style=discord.ButtonStyle.secondary, row=0
    )
    async def warn_only(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        targets = self.cog.small_guilds()
        if not targets:
            await interaction.response.send_message(
                "Nothing to warn — every server is either approved or at the "
                f"{self.cog.threshold():,} member minimum.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        warned, _ = await self.cog.sweep(leave=False)
        await self.refresh_message()
        note = ""
        if warned == 0:
            note = (
                "\n\nNone of them could be posted in — the bot has no channel "
                "there it can write a normal message to."
            )
        await interaction.followup.send(
            f"📨 Warned **{warned:,}** of **{len(targets):,}** server(s). "
            "Nothing was removed." + note,
            ephemeral=True,
        )

    @discord.ui.button(
        label="Leave small servers", style=discord.ButtonStyle.danger, row=0
    )
    async def leave_small(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        targets = self.cog.small_guilds()
        if not targets:
            await interaction.response.send_message(
                "Nothing to leave — every server is either approved or at the "
                f"{self.cog.threshold():,} member minimum.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"⚠️ This warns, then leaves **{len(targets):,}** server(s) below "
            f"**{self.cog.threshold():,}** members that you haven't approved. "
            "Continue?",
            view=LeaveConfirm(self.cog, self.author_id, self, len(targets)),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Minimum members", style=discord.ButtonStyle.secondary, row=1
    )
    async def set_minimum(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(ThresholdModal(self))

    @discord.ui.button(
        label="Approve a server", style=discord.ButtonStyle.success, row=1
    )
    async def approve_server(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(ApproveModal(self))

    @discord.ui.button(
        label="Unapprove a server", style=discord.ButtonStyle.secondary, row=1
    )
    async def unapprove_server(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not self.cog.approved_ids():
            await interaction.response.send_message(
                "No server is approved yet.", ephemeral=True
            )
            return
        await interaction.response.send_modal(RevokeModal(self))

    @discord.ui.button(
        label="Warn embed", style=discord.ButtonStyle.secondary, row=2
    )
    async def warn_embed(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(EmbedModal(self, "warn"))

    @discord.ui.button(
        label="Leave embed", style=discord.ButtonStyle.secondary, row=2
    )
    async def leave_embed(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(EmbedModal(self, "leave"))

    @discord.ui.button(
        label="Preview embeds", style=discord.ButtonStyle.secondary, row=2
    )
    async def preview_embeds(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "Run this from inside a server to preview the cards.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            content=(
                "Preview — placeholders filled in as this server would see "
                "them. Nothing was sent to anyone."
            ),
            embeds=[
                await self.cog.render_embed("warn", guild),
                await self.cog.render_embed("leave", guild),
            ],
            ephemeral=True,
        )


class LeaveConfirm(discord.ui.View):
    """Green-light for the bulk leave, since it cannot be undone."""

    def __init__(
        self,
        cog: MemberGating,
        author_id: int,
        menu: GatingMenu,
        count: int,
    ) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.author_id = author_id
        self.menu = menu
        self.count = count

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the bot admin who opened this panel can confirm.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Warn & leave", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content=f"🚪 Working through **{self.count:,}** server(s)…", view=None
        )
        warned, left = await self.cog.sweep(leave=True)
        await interaction.edit_original_response(
            content=(
                f"✅ Warned **{warned:,}** of **{self.count:,}** server(s) and "
                f"left **{left:,}**."
            )
        )
        await self.menu.refresh_message()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content="Cancelled — nothing was warned and nothing was removed.",
            view=None,
        )
        self.stop()


class ThresholdModal(discord.ui.Modal, title="Minimum members"):
    """Collects the new member minimum."""

    def __init__(self, menu: GatingMenu) -> None:
        super().__init__()
        self.menu = menu
        self.amount = discord.ui.TextInput(
            label="Minimum member count",
            placeholder="e.g. 100",
            default=str(menu.cog.threshold()),
            max_length=9,
            required=True,
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = str(self.amount.value).replace(",", "").strip()
        if not text.isdigit() or int(text) < 1:
            await interaction.response.send_message(
                "That isn't a whole number above zero.", ephemeral=True
            )
            return
        await self.menu.cog.set_threshold(int(text))
        await self.menu.refresh(interaction)


class ApproveModal(discord.ui.Modal, title="Approve a server"):
    """Adds one guild id to the approved list."""

    def __init__(self, menu: GatingMenu) -> None:
        super().__init__()
        self.menu = menu
        self.guild = discord.ui.TextInput(
            label="Server ID",
            placeholder="Right-click the server → Copy Server ID",
            max_length=21,
            required=True,
        )
        self.add_item(self.guild)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild_id = parse_guild_id(str(self.guild.value))
        if guild_id is None:
            await interaction.response.send_message(
                "That doesn't look like a server ID — turn on Developer Mode, "
                "right-click the server and use **Copy Server ID**.",
                ephemeral=True,
            )
            return

        guild = self.menu.cog.bot.get_guild(guild_id)
        added = await self.menu.cog.approve(guild_id)
        await self.menu.refresh(interaction)
        name = (
            discord.utils.escape_markdown(guild.name)
            if guild is not None
            else "not a server I'm in right now"
        )
        await interaction.followup.send(
            (
                f"✅ Approved **{name}** (`{guild_id}`) — it will never be "
                "warned or removed."
                if added
                else f"ℹ️ **{name}** (`{guild_id}`) was already approved."
            ),
            ephemeral=True,
        )


class RevokeModal(discord.ui.Modal, title="Unapprove a server"):
    """Removes one guild id from the approved list."""

    def __init__(self, menu: GatingMenu) -> None:
        super().__init__()
        self.menu = menu
        self.guild = discord.ui.TextInput(
            label="Server ID",
            placeholder="The id you approved earlier",
            max_length=21,
            required=True,
        )
        self.add_item(self.guild)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild_id = parse_guild_id(str(self.guild.value))
        if guild_id is None:
            await interaction.response.send_message(
                "That doesn't look like a server ID.", ephemeral=True
            )
            return

        removed = await self.menu.cog.revoke(guild_id)
        await self.menu.refresh(interaction)
        await interaction.followup.send(
            (
                f"✅ `{guild_id}` is no longer approved — it's gated again."
                if removed
                else f"ℹ️ `{guild_id}` wasn't on the approved list."
            ),
            ephemeral=True,
        )


class EmbedModal(discord.ui.Modal):
    """Rewrites one of the two cards. A blank box restores the default."""

    def __init__(self, menu: GatingMenu, kind: str) -> None:
        super().__init__(title="Warning card" if kind == "warn" else "Leaving card")
        self.menu = menu
        self.kind = kind
        spec = menu.cog.embed_spec(kind)

        self.embed_title = discord.ui.TextInput(
            label="Title",
            default=spec["title"],
            max_length=256,
            required=False,
            placeholder="Blank = the default title",
        )
        self.embed_body = discord.ui.TextInput(
            label="Description",
            style=discord.TextStyle.paragraph,
            default=spec["description"],
            max_length=4000,
            required=False,
            placeholder="Blank = the default text",
        )
        self.embed_colour = discord.ui.TextInput(
            label="Colour",
            default=spec["color"],
            max_length=9,
            required=False,
            placeholder="#faa61a, or warning / success / neutral / info",
        )
        self.add_item(self.embed_title)
        self.add_item(self.embed_body)
        self.add_item(self.embed_colour)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        colour = str(self.embed_colour.value or "").strip()
        if colour and parse_colour(colour, -1) == -1:
            await interaction.response.send_message(
                "That colour isn't readable — use a hex code like `#faa61a` or "
                "one of `warning`, `success`, `neutral`, `info`.",
                ephemeral=True,
            )
            return

        await self.menu.cog.set_embed(
            self.kind,
            {
                "title": str(self.embed_title.value or ""),
                "description": str(self.embed_body.value or ""),
                "color": colour,
            },
        )
        await self.menu.refresh(interaction)
        await interaction.followup.send(
            (
                "✅ The warning card is updated."
                if self.kind == "warn"
                else "✅ The leaving card is updated."
            )
            + " Blank boxes were reset to the default.",
            ephemeral=True,
        )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MemberGating(bot))
