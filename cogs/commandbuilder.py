"""A chat command builder: ``!buildcommand`` opens a block editor in Discord.

The editor is deliberately UI-first. Admins add blocks with dropdowns and
modals, open an ``if`` block's two branches as separate pages, and keep
subcommands and a keyword listener on the same card. Save writes to
``data/commandbuilder.json`` and the dispatcher below makes the command work
with the normal prefix immediately.

Built commands can be personal (their author only), per guild, or global.
Guild and global commands require Administrator to run; a personal command
belongs to its author and runs for nobody else. The runner, validation and
storage live in :mod:`utils.commandbuilder`.
"""

from __future__ import annotations

import functools
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import discord
from discord.ext import commands

from config import EMBED_COLOR, PREFIX
from utils.commandbuilder import (
    ACTION_BLOCKS,
    ADD_OPTIONS,
    CONDITION_HINTS,
    MAX_ACTION_REASON,
    MAX_ACTION_TARGET,
    MAX_BLOCKS,
    MAX_COMMANDS,
    MAX_DELAY,
    MAX_DURATION_TEXT,
    MAX_JSON_PATH,
    MAX_NICKNAME,
    MAX_ROLE_TEXT,
    MAX_ROULETTE_SECONDS,
    MAX_SUBCOMMANDS,
    MAX_TEXT,
    MIN_ROULETTE_SECONDS,
    NAME_RE,
    PERMISSIONS,
    RESERVED_NAMES,
    CommandStore,
    Runner,
    block_emoji,
    condition_expression,
    definition_key,
    has_required_permission,
    make_block,
    new_definition,
    permission_label,
    required_permission,
    summarize_block,
    update_block,
    validate_definition,
)
from utils.core.views import SimpleLayout, swap_layout_message

logger = logging.getLogger("slimey.commandbuilder")

EMBED_ERROR = 0xED4245
EMBED_SUCCESS = 0x57F287
VIEW_TIMEOUT = 900
RUN_COOLDOWN = 2.0
LISTENER_COOLDOWN = 3.0

def _may_use_builder(bot: commands.Bot, user: discord.abc.User) -> bool:
    """Server admins, plus IDs an admin allowed with `!admin builder allow`."""
    permissions = getattr(user, "guild_permissions", None)
    if getattr(permissions, "administrator", False):
        return True
    allowed = getattr(bot, "builder_user_ids", None) or ()
    return int(user.id) in {int(value) for value in allowed}


async def builder_permission(ctx: commands.Context) -> bool:
    """The check shared by every builder command."""
    return _may_use_builder(ctx.bot, ctx.author)


ButtonHandler = Callable[[discord.Interaction, "Session | None"], Awaitable[None]]
SelectHandler = Callable[[discord.Interaction, "Session | None", list[str]], Awaitable[None]]
ModalHandler = Callable[
    [discord.Interaction, "Session | None", dict[str, str]], Awaitable[None]
]


# ---------------------------------------------------------------------------
# UI plumbing
# ---------------------------------------------------------------------------


class HandlerButton(discord.ui.Button):
    """A button that forwards its click to a handler bound to a session."""

    def __init__(self, handler: ButtonHandler, session: "Session | None", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._handler = handler
        self._session = session

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction, self._session)


class HandlerSelect(discord.ui.Select):
    """A select menu that forwards its values to a handler bound to a session."""

    def __init__(self, handler: SelectHandler, session: "Session | None", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._handler = handler
        self._session = session

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction, self._session, self.values)


class BuilderModal(discord.ui.Modal):
    """A modal whose fields and submit handler are supplied by the builder."""

    def __init__(
        self,
        *,
        title: str,
        fields: list[dict[str, Any]],
        session: "Session | None",
        handler: ModalHandler,
    ) -> None:
        super().__init__(title=title, timeout=600)
        self.inputs: dict[str, discord.ui.TextInput] = {}
        for spec in fields:
            item = discord.ui.TextInput(
                label=spec["label"],
                placeholder=spec.get("placeholder"),
                style=spec.get("style", discord.TextStyle.short),
                required=spec.get("required", True),
                max_length=spec.get("max_length", 4_000),
                default=spec.get("default"),
                min_length=spec.get("min_length", 0),
            )
            self.add_item(item)
            self.inputs[spec["key"]] = item
        self._session = session
        self._handler = handler

    async def on_submit(self, interaction: discord.Interaction) -> None:
        values = {key: item.value for key, item in self.inputs.items()}
        try:
            await self._handler(interaction, self._session, values)
        except ValueError as error:
            await self._report(interaction, str(error))
        except Exception:
            logger.exception("command builder modal failed")
            await self._report(
                interaction, "Something went wrong while saving that. Try again."
            )

    @staticmethod
    async def _report(interaction: discord.Interaction, text: str) -> None:
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"⚠️ {text}", ephemeral=True)
            else:
                await interaction.response.send_message(f"⚠️ {text}", ephemeral=True)
        except discord.HTTPException:
            pass


@dataclass
class Session:
    """One open builder card, including its unsaved draft."""

    definition: dict
    author_id: int
    guild_id: int
    channel_id: int
    ctx: commands.Context
    original_key: str | None = None
    path: list[tuple] = field(default_factory=list)
    selected: int | None = None
    selected_sub: str | None = None
    panel: str = "blocks"


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------


class CommandBuilder(commands.Cog):
    """Build, edit and run custom commands from a Discord chat wizard."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.store = CommandStore()
        self._run_last: dict[tuple[int, int, str], float] = {}
        self._listener_last: dict[tuple[int, str, int], float] = {}

    async def cog_load(self) -> None:
        await self.store.load()

    # -- cards ---------------------------------------------------------

    @staticmethod
    def _box(color: int = EMBED_COLOR, *items: discord.ui.Item) -> discord.ui.Container:
        container = discord.ui.Container(accent_color=color)
        for item in items:
            container.add_item(item)
        return container

    async def _error(self, ctx: commands.Context, text: str) -> None:
        await ctx.send(
            view=SimpleLayout(
                self._box(
                    EMBED_ERROR,
                    discord.ui.TextDisplay(f"❌ {text}"),
                )
            )
        )

    @staticmethod
    def _describe(definition: dict) -> str:
        parts = [f"{len(definition.get('blocks') or []):,} block(s)"]
        subcommands = definition.get("subcommands") or {}
        if subcommands:
            parts.append(f"{len(subcommands)} subcommand(s)")
        if (definition.get("listener") or {}).get("enabled"):
            parts.append("listener on")
        return " · ".join(parts)

    @staticmethod
    def _scope_text(definition: dict) -> str:
        scope = definition.get("scope")
        if scope == "user":
            return "personal command · only you"
        if scope == "global":
            return "global command"
        return "guild command · this server"

    @staticmethod
    def _access_text(definition: dict) -> str:
        """Who can run a command, in the words used on cards and in errors."""
        if definition.get("scope") == "user":
            return "only its author"
        permission = required_permission(definition)
        if permission == "everyone":
            return "everyone"
        if permission == "administrator":
            return "administrators"
        return f"members with **{permission_label(definition)}**"

    @staticmethod
    def _audience_text(definition: dict) -> str:
        if definition.get("scope") == "user":
            return "only you can run it"
        return f"{CommandBuilder._access_text(definition)} can run it"

    def _intro_view(self) -> SimpleLayout:
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                "# 🧱 Command builder\n"
                "Build a command right here in chat. Blocks run top to bottom: send "
                "messages, post embeds, store variables, branch with **if / else**, "
                "fetch a URL, pull values out of JSON, run moderation actions, or "
                "wait. Add subcommands and a keyword listener from "
                "the same card, then save it for yourself, this server, or globally.\n\n"
                "**Good to know**\n"
                "• Guild and global commands run only for members with the "
                "command's chosen run permission; personal commands only for "
                "their author.\n"
                "• Personal commands follow you between servers; guild commands stay "
                "in their server; global commands run anywhere.\n"
                "• Text supports `{author}`, `{guild}`, `{channel}`, `{args}`, "
                "`{arg0}`, `{var:name}`, `{prefix}` and `{now}`."
            ),
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(
                f"-# `{PREFIX}buildcommand new <name> [user|guild|global]` · "
                f"`{PREFIX}buildcommand edit <name>` · "
                f"`{PREFIX}buildcommand list` · "
                f"`{PREFIX}buildcommand remove <name>`"
            ),
        )
        row = discord.ui.ActionRow()
        row.add_item(
            HandlerButton(
                self._on_new_from_intro,
                None,
                style=discord.ButtonStyle.primary,
                label="Create a command",
                emoji="🆕",
            )
        )
        row.add_item(
            HandlerButton(
                self._on_reference,
                None,
                style=discord.ButtonStyle.secondary,
                label="Block reference",
                emoji="📖",
            )
        )
        container.add_item(row)
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    def _reference_view(self) -> SimpleLayout:
        conditions = "\n".join(f"`{example}`" for example in CONDITION_HINTS.values())
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                "# 📖 Builder reference\n\n"
                "**Placeholders** — in message, embed and request text\n"
                "`{author}` · `{author.mention}` · `{author.id}`\n"
                "`{guild}` · `{guild.id}` · `{channel}` · `{channel.mention}`\n"
                "`{args}` (everything after the command) · `{arg0}`, `{arg1}` …\n"
                "`{var:name}` · `{prefix}` · `{now}` · `{date}`\n\n"
                "**Conditions** — used by If blocks\n"
                f"{conditions}\n\n"
                "**Scopes** — personal commands only run for their author, guild "
                "commands only in this server, and global commands in any server.\n\n"
                "**HTTP requests** — GET or POST, saved into a variable. Eight second "
                "timeout, no redirects, and private or local addresses are refused.\n\n"
                "**JSON** — add **Extract from JSON**, point it at the response "
                "variable, and use a path such as `recenttracks.track.0.name` or "
                "`recenttracks.track.0.artist.#text`. Bracket indexes like `[0]`, "
                "quoted keys like `[\"some.key\"]`, and a leading `$` also work. "
                "Missing paths save an empty value.\n\n"
                "**Run access** — use the **Access** button to choose the permission "
                "members need to run a guild or global command. Personal commands "
                "stay author-only.\n\n"
                "**Member actions** — rename, add/remove role, timeout, untimeout, "
                "kick, ban, unban, jail and unjail. Targets accept `{arg0}`, mentions, "
                "IDs or names; durations look like `30m`, `2h` or `7d`. These act with "
                "my permissions and respect role hierarchy.\n\n"
                "**Jail roulette** — post an editable embed, react to enter, wait for "
                "the countdown, then jail one random reactor. It skips anyone it can't "
                "punish and shows `{winner}` and `{tried}` in the result.\n\n"
                "**Subcommands** — run as `!command sub`; the root blocks run when no "
                "subcommand matches, and a command with only subcommands lists them.\n\n"
                "**Listeners** — when a guild message contains the keyword, the root "
                "blocks run with that message as the invocation."
            ),
        )
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    def _blocks_view(self, session: Session) -> discord.ui.LayoutView:
        definition = session.definition
        blocks = self._blocks(session)
        scope = self._scope_text(definition)
        state = "saved" if session.original_key else "draft"
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                f"# 🧱 {PREFIX}{definition['name']}\n"
                f"-# {scope} · {state} · {self._describe(definition)}"
            ),
        )

        path_label = self._path_label(session)
        if path_label:
            container.add_item(
                discord.ui.TextDisplay(f"**Editing:** {path_label}")
            )

        lines = []
        for index, block in enumerate(blocks):
            marker = "▶" if index == session.selected else "•"
            lines.append(
                f"{marker} `{index + 1}.` {block_emoji(block)} {summarize_block(block)}"
            )
        body = "\n".join(lines) if lines else "-# No blocks here yet — add one below."
        container.add_item(
            discord.ui.TextDisplay(
                f"**Blocks** · {len(blocks)}/{MAX_BLOCKS}\n{body}"
            )
        )

        if session.selected is not None and 0 <= session.selected < len(blocks):
            container.add_item(
                discord.ui.TextDisplay(
                    f"**Selected:** {block_emoji(blocks[session.selected])} "
                    f"{summarize_block(blocks[session.selected])}"
                )
            )

        container.add_item(
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small)
        )

        add_options = [
            discord.SelectOption(
                label=label,
                value=value,
                description=description,
                emoji=emoji,
            )
            for value, (emoji, label, description) in ADD_OPTIONS.items()
        ]
        add_options.append(
            discord.SelectOption(
                label="Name & scope",
                value="settings",
                description="Rename, describe, or make this command global",
                emoji="✏️",
            )
        )
        add_row = discord.ui.ActionRow()
        add_row.add_item(
            HandlerSelect(
                self._on_add_select,
                session,
                placeholder="➕ Add a block…",
                options=add_options,
            )
        )
        container.add_item(add_row)

        if blocks:
            block_options = []
            for index, block in enumerate(blocks):
                label = f"{index + 1}. {summarize_block(block, short=True)}"
                block_options.append(
                    discord.SelectOption(
                        label=label[:100],
                        value=str(index),
                        description=summarize_block(block)[:100],
                        emoji=block_emoji(block),
                        default=index == session.selected,
                    )
                )
            select_row = discord.ui.ActionRow()
            select_row.add_item(
                HandlerSelect(
                    self._on_block_select,
                    session,
                    placeholder="🔎 Select a block to edit…",
                    options=block_options,
                )
            )
            container.add_item(select_row)
        else:
            empty_row = discord.ui.ActionRow()
            empty_row.add_item(
                HandlerSelect(
                    self._on_block_select,
                    session,
                    placeholder="🔎 No blocks to select yet",
                    options=[
                        discord.SelectOption(
                            label="No blocks", value="none", description="Add one above"
                        )
                    ],
                    disabled=True,
                )
            )
            container.add_item(empty_row)

        selected = session.selected
        valid = selected is not None and 0 <= selected < len(blocks)
        is_if = valid and blocks[selected]["type"] == "if"
        row = discord.ui.ActionRow()
        row.add_item(
            HandlerButton(
                self._on_edit_block,
                session,
                style=discord.ButtonStyle.secondary,
                label="Edit",
                emoji="✏️",
                disabled=not valid,
            )
        )
        row.add_item(
            HandlerButton(
                self._on_delete_block,
                session,
                style=discord.ButtonStyle.danger,
                label="Delete",
                emoji="🗑️",
                disabled=not valid,
            )
        )
        row.add_item(
            HandlerButton(
                functools.partial(self._on_move_block, direction=-1),
                session,
                style=discord.ButtonStyle.secondary,
                label="Up",
                emoji="⬆️",
                disabled=not valid or selected == 0,
            )
        )
        row.add_item(
            HandlerButton(
                functools.partial(self._on_move_block, direction=1),
                session,
                style=discord.ButtonStyle.secondary,
                label="Down",
                emoji="⬇️",
                disabled=not valid or selected == len(blocks) - 1,
            )
        )
        row.add_item(
            HandlerButton(
                self._on_open_branch,
                session,
                style=discord.ButtonStyle.primary,
                label="Branches",
                emoji="🔀",
                disabled=not is_if,
            )
        )
        container.add_item(row)

        nav = discord.ui.ActionRow()
        nav.add_item(
            HandlerButton(
                self._on_subcommands_panel,
                session,
                style=discord.ButtonStyle.secondary,
                label="Subcommands",
                emoji="🧩",
            )
        )
        nav.add_item(
            HandlerButton(
                self._on_listener_panel,
                session,
                style=discord.ButtonStyle.secondary,
                label="Listener",
                emoji="👂",
            )
        )
        nav.add_item(
            HandlerButton(
                self._on_permissions_panel,
                session,
                style=discord.ButtonStyle.secondary,
                label="Access",
                emoji="🔐",
            )
        )
        nav.add_item(
            HandlerButton(
                self._on_back if session.path else self._on_close,
                session,
                style=discord.ButtonStyle.secondary,
                label="Back" if session.path else "Close",
                emoji="↩️" if session.path else "✖️",
            )
        )
        container.add_item(nav)

        actions = discord.ui.ActionRow()
        actions.add_item(
            HandlerButton(
                self._on_save,
                session,
                style=discord.ButtonStyle.success,
                label="Save",
                emoji="💾",
            )
        )
        actions.add_item(
            HandlerButton(
                self._on_test,
                session,
                style=discord.ButtonStyle.primary,
                label="Test run",
                emoji="▶️",
            )
        )
        container.add_item(actions)

        container.add_item(
            discord.ui.TextDisplay(
                f"-# Test runs use `hello world` as the arguments. "
                f"Run the saved command with `{PREFIX}{definition['name']}`."
            )
        )
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    def _branch_view(self, session: Session) -> discord.ui.LayoutView:
        blocks = self._blocks(session)
        index = session.selected
        if index is None or not 0 <= index < len(blocks) or blocks[index]["type"] != "if":
            session.panel = "blocks"
            return self._blocks_view(session)
        block = blocks[index]
        then_count = len(block.get("then") or [])
        else_count = len(block.get("else") or [])
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                f"# 🔀 Branches for block {index + 1}\n"
                f"-# If {condition_expression(block.get('condition') or {})}\n\n"
                f"**Then** — {then_count} block(s)\n"
                f"**Else** — {else_count} block(s)"
            ),
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(
                "Open a branch to add blocks that run only on that path. "
                "The If block's condition can be changed from the main page."
            ),
        )
        row = discord.ui.ActionRow()
        row.add_item(
            HandlerButton(
                functools.partial(self._on_branch_side, side="then"),
                session,
                style=discord.ButtonStyle.primary,
                label=f"Then ({then_count})",
                emoji="✅",
            )
        )
        row.add_item(
            HandlerButton(
                functools.partial(self._on_branch_side, side="else"),
                session,
                style=discord.ButtonStyle.secondary,
                label=f"Else ({else_count})",
                emoji="➖",
            )
        )
        row.add_item(
            HandlerButton(
                self._on_branch_back,
                session,
                style=discord.ButtonStyle.secondary,
                label="Back",
                emoji="↩️",
            )
        )
        container.add_item(row)
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    def _subcommands_view(self, session: Session) -> discord.ui.LayoutView:
        definition = session.definition
        subcommands = definition.get("subcommands") or {}
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                f"# 🧩 Subcommands for {PREFIX}{definition['name']}\n"
                f"-# {len(subcommands)}/{MAX_SUBCOMMANDS} · each runs as "
                f"`{PREFIX}{definition['name']} <name>`"
            ),
        )
        if subcommands:
            lines = [
                f"• `{name}` — {len(sub.get('blocks') or []):,} block(s)"
                + (f" · {sub['description']}" if sub.get("description") else "")
                for name, sub in subcommands.items()
            ]
            container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        else:
            container.add_item(
                discord.ui.TextDisplay(
                    "-# No subcommands yet. The root blocks run when no subcommand matches."
                )
            )

        if subcommands:
            options = [
                discord.SelectOption(
                    label=name[:100],
                    value=name,
                    description=(sub.get("description") or "No description")[:100],
                    default=name == session.selected_sub,
                )
                for name, sub in list(subcommands.items())[:25]
            ]
            sub_row = discord.ui.ActionRow()
            sub_row.add_item(
                HandlerSelect(
                    self._on_sub_select,
                    session,
                    placeholder="🔎 Select a subcommand…",
                    options=options,
                )
            )
            container.add_item(sub_row)
        container.add_item(
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small)
        )
        row = discord.ui.ActionRow()
        row.add_item(
            HandlerButton(
                self._on_sub_add,
                session,
                style=discord.ButtonStyle.primary,
                label="Add",
                emoji="➕",
                disabled=len(subcommands) >= MAX_SUBCOMMANDS,
            )
        )
        row.add_item(
            HandlerButton(
                self._on_sub_edit,
                session,
                style=discord.ButtonStyle.secondary,
                label="Edit blocks",
                emoji="✏️",
                disabled=session.selected_sub not in subcommands,
            )
        )
        row.add_item(
            HandlerButton(
                self._on_sub_delete,
                session,
                style=discord.ButtonStyle.danger,
                label="Delete",
                emoji="🗑️",
                disabled=session.selected_sub not in subcommands,
            )
        )
        row.add_item(
            HandlerButton(
                functools.partial(self._on_panel_back, panel="blocks"),
                session,
                style=discord.ButtonStyle.secondary,
                label="Back",
                emoji="↩️",
            )
        )
        container.add_item(row)
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    def _listener_view(self, session: Session) -> discord.ui.LayoutView:
        definition = session.definition
        listener = definition.get("listener") or {}
        enabled = bool(listener.get("enabled"))
        channel = listener.get("channel_id")
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                f"# 👂 Listener for {PREFIX}{definition['name']}\n"
                f"**Status:** {'on' if enabled else 'off'}\n"
                f"**Keyword:** {listener.get('contains') or '—'}\n"
                f"**Channel:** {f'<#{channel}>' if channel else 'any channel in this server'}\n\n"
                "When a member's message contains the keyword, this command's root "
                "blocks run with that message as `{args}` and `{author}`. The "
                "speaker must have the command's chosen run permission; personal "
                "listeners stay author-only."
            ),
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small),
        )
        row = discord.ui.ActionRow()
        row.add_item(
            HandlerButton(
                self._on_listener_configure,
                session,
                style=discord.ButtonStyle.primary,
                label="Configure",
                emoji="✏️",
            )
        )
        row.add_item(
            HandlerButton(
                self._on_listener_toggle,
                session,
                style=discord.ButtonStyle.secondary,
                label="Turn off" if enabled else "Turn on",
                emoji="⏸️" if enabled else "▶️",
            )
        )
        row.add_item(
            HandlerButton(
                functools.partial(self._on_panel_back, panel="blocks"),
                session,
                style=discord.ButtonStyle.secondary,
                label="Back",
                emoji="↩️",
            )
        )
        container.add_item(row)
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    def _saved_view(self, session: Session) -> SimpleLayout:
        definition = session.definition
        subcommands = definition.get("subcommands") or {}
        scope = self._scope_text(definition)
        audience = self._audience_text(definition)
        lines = [
            f"# ✅ Saved `{PREFIX}{definition['name']}`",
            f"-# {scope} · {self._describe(definition)}",
            "",
            f"Run it with `{PREFIX}{definition['name']}` — {audience}.",
        ]
        if subcommands:
            usage = " · ".join(
                f"`{PREFIX}{definition['name']} {name}`" for name in list(subcommands)[:10]
            )
            lines.append(f"Subcommands: {usage}")
        if (definition.get("listener") or {}).get("enabled"):
            lines.append(
                f'Listening for "{definition["listener"]["contains"]}" in guild messages.'
            )
        lines.append(
            f"-# Edit again with `{PREFIX}buildcommand edit {definition['name']}`."
        )
        container = self._box(
            EMBED_SUCCESS,
            discord.ui.TextDisplay("\n".join(lines)),
        )
        row = discord.ui.ActionRow()
        row.add_item(
            HandlerButton(
                self._on_keep_editing,
                session,
                style=discord.ButtonStyle.secondary,
                label="Keep editing",
                emoji="✏️",
            )
        )
        container.add_item(row)
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    def _closed_view(self, session: Session, reason: str = "Builder closed") -> SimpleLayout:
        name = session.definition["name"]
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                f"# ✖️ {reason}\n"
                f"-# Unsaved changes were discarded. Reopen it with "
                f"`{PREFIX}buildcommand edit {name}`."
            ),
        )
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    # -- path helpers --------------------------------------------------

    def _blocks(self, session: Session) -> list[dict]:
        """The block list at the session's current path (mutating the draft)."""
        blocks = session.definition["blocks"]
        for step in session.path:
            if step[0] == "sub":
                sub = (session.definition.get("subcommands") or {}).get(step[1])
                if sub is None:
                    session.path = []
                    return session.definition["blocks"]
                blocks = sub.setdefault("blocks", [])
            elif step[0] == "branch":
                index, side = step[1], step[2]
                if not 0 <= index < len(blocks):
                    session.path = []
                    return session.definition["blocks"]
                block = blocks[index]
                if block.get("type") != "if":
                    session.path = []
                    return session.definition["blocks"]
                blocks = block.setdefault(side, [])
            else:
                session.path = []
                return session.definition["blocks"]
        return blocks

    def _path_label(self, session: Session) -> str:
        labels = []
        for step in session.path:
            if step[0] == "sub":
                labels.append(f"subcommand `{step[1]}`")
            else:
                labels.append(f"block {step[1] + 1} → {step[2]}")
        return " → ".join(labels)

    # -- interaction helpers -------------------------------------------

    async def _owns(
        self, interaction: discord.Interaction, session: Session | None
    ) -> bool:
        if session is not None and interaction.user.id != session.author_id:
            await self._fail(
                interaction,
                "This builder belongs to someone else. Run the command "
                "yourself to edit your own.",
            )
            return False
        return True

    async def _fail(self, interaction: discord.Interaction, text: str) -> None:
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"⚠️ {text}", ephemeral=True)
            else:
                await interaction.response.send_message(
                    f"⚠️ {text}", ephemeral=True
                )
        except discord.HTTPException:
            pass

    async def _refresh(self, interaction: discord.Interaction, session: Session) -> None:
        try:
            await swap_layout_message(interaction, self._builder_view(session))
        except discord.HTTPException:
            logger.debug("could not refresh the builder card", exc_info=True)

    async def _refresh_modal(
        self, interaction: discord.Interaction, session: Session
    ) -> None:
        view = self._builder_view(session)
        if not interaction.response.is_done():
            try:
                await interaction.response.edit_message(view=view)
                return
            except discord.HTTPException:
                logger.debug("edit_message refused a modal submit", exc_info=True)
        try:
            if interaction.message is not None:
                await interaction.message.edit(view=view)
            else:
                await interaction.followup.send(view=view)
        except discord.HTTPException:
            logger.debug("could not refresh the builder card", exc_info=True)

    def _builder_view(self, session: Session) -> discord.ui.LayoutView:
        if session.panel == "subcommands":
            return self._subcommands_view(session)
        if session.panel == "listener":
            return self._listener_view(session)
        if session.panel == "permissions":
            return self._permissions_view(session)
        if session.panel == "branch":
            return self._branch_view(session)
        return self._blocks_view(session)

    def _permissions_view(self, session: Session) -> discord.ui.LayoutView:
        definition = session.definition
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay(
                f"# 🔐 Run access for {PREFIX}{definition['name']}\n"
                f"-# {self._scope_text(definition)}\n\n"
                "Choose which permission a member needs to run this command. "
                "Administrator always passes; **Everyone** removes the permission "
                "check. Personal commands stay author-only."
            ),
        )
        if definition.get("scope") == "user":
            container.add_item(
                discord.ui.TextDisplay(
                    "This is a personal command. To require a permission, change "
                    "its scope to guild or global with **Name & scope**."
                )
            )
        else:
            current = required_permission(definition)
            options = [
                discord.SelectOption(
                    label=label,
                    value=value,
                    description=(
                        "No permission needed"
                        if value == "everyone"
                        else f"Requires {label}"
                    ),
                    default=value == current,
                )
                for value, label in PERMISSIONS.items()
            ]
            row = discord.ui.ActionRow()
            row.add_item(
                HandlerSelect(
                    self._on_permission_select,
                    session,
                    placeholder=f"🔐 Run permission: {permission_label(definition)}",
                    options=options,
                )
            )
            container.add_item(row)
            container.add_item(
                discord.ui.TextDisplay(
                    "-# Member-action blocks use my permissions. Choose this access "
                    "level carefully, then press **Save** on the main page."
                )
            )
        container.add_item(
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small)
        )
        back = discord.ui.ActionRow()
        back.add_item(
            HandlerButton(
                functools.partial(self._on_panel_back, panel="blocks"),
                session,
                style=discord.ButtonStyle.secondary,
                label="Back",
                emoji="↩️",
            )
        )
        container.add_item(back)
        return SimpleLayout(container, timeout=VIEW_TIMEOUT)

    async def _on_permissions_panel(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        session.panel = "permissions"
        session.path = []
        await self._refresh(interaction, session)

    async def _on_permission_select(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: list[str],
    ) -> None:
        if not await self._owns(interaction, session):
            return
        if session.definition.get("scope") == "user":
            await self._fail(
                interaction,
                "Personal commands always run only for their author. Change the "
                "scope first to require a permission.",
            )
            return
        value = values[0] if values else ""
        if value not in PERMISSIONS:
            await self._fail(interaction, "That permission is not supported.")
            return
        session.definition["required_permission"] = value
        await self._refresh(interaction, session)

    # -- name rules ----------------------------------------------------

    def _name_problems(
        self,
        guild_id: int,
        name: str,
        scope: str,
        *,
        author_id: int = 0,
        original_key: str | None = None,
    ) -> str | None:
        name = name.strip().lower()
        if scope not in ("user", "guild", "global"):
            return "The scope must be `user`, `guild` or `global`."
        if not NAME_RE.match(name):
            return "Command names are 1-32 characters of a-z, 0-9, _ or -."
        if name in RESERVED_NAMES:
            return f"`{name}` is reserved for the bot."
        if self.bot.get_command(name) is not None:
            return f"`{name}` is already a bot command. Pick another name."
        if scope == "user":
            key = f"user:{int(author_id)}:{name}"
            if self.store.key_exists(key) and key != original_key:
                return f"You already have a personal command called `{name}`."
            if (
                self.store.user_count(author_id) >= MAX_COMMANDS
                and key != original_key
            ):
                return f"You already have {MAX_COMMANDS} personal built commands."
        elif scope == "global":
            if (
                self.store.global_owner(name) is not None
                and f"global:::{name}" != original_key
            ):
                return f"A global command called `{name}` already exists."
            if (
                self.store.global_count() >= MAX_COMMANDS
                and f"global:::{name}" != original_key
            ):
                return f"There are already {MAX_COMMANDS} global built commands."
        else:
            key = f"guild:{int(guild_id)}:{name}"
            if self.store.key_exists(key) and key != original_key:
                return f"A guild command called `{name}` already exists in this server."
            if (
                self.store.guild_count(guild_id) >= MAX_COMMANDS
                and key != original_key
            ):
                return f"This server already has {MAX_COMMANDS} built commands."
        return None

    async def _can_manage(self, ctx: commands.Context, definition: dict) -> bool:
        scope = definition.get("scope")
        if scope == "user":
            return int(definition.get("created_by") or 0) == ctx.author.id
        if scope != "global":
            return True
        if int(definition.get("created_by") or 0) == ctx.author.id:
            return True
        return await self.bot.is_owner(ctx.author)

    # -- builder entry points -----------------------------------------

    def _new_session(
        self, ctx: commands.Context, definition: dict, *, original_key: str | None = None
    ) -> Session:
        return Session(
            definition=definition,
            author_id=ctx.author.id,
            guild_id=ctx.guild.id,
            channel_id=ctx.channel.id,
            ctx=ctx,
            original_key=original_key,
        )

    def _create_modal(self) -> BuilderModal:
        return BuilderModal(
            title="New command",
            session=None,
            handler=self._on_create_submit,
            fields=[
                {
                    "key": "name",
                    "label": "Command name",
                    "placeholder": "test",
                    "required": True,
                    "max_length": 32,
                    "default": "",
                },
                {
                    "key": "description",
                    "label": "Description (optional)",
                    "placeholder": "What does it do?",
                    "required": False,
                    "max_length": 100,
                    "default": "",
                },
                {
                    "key": "scope",
                    "label": "Scope: user, guild or global",
                    "placeholder": "guild",
                    "required": True,
                    "max_length": 6,
                    "default": "guild",
                },
            ],
        )

    async def _on_new_from_intro(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        await self._owns(interaction, session)
        await interaction.response.send_modal(self._create_modal())

    async def _on_reference(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        await interaction.response.send_message(
            view=self._reference_view(), ephemeral=True
        )

    async def _on_create_submit(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: dict[str, str],
    ) -> None:
        scope = values.get("scope", "guild").strip().lower()
        if scope not in ("user", "guild", "global"):
            raise ValueError("The scope must be `user`, `guild` or `global`.")
        name = values.get("name", "").strip().lower()
        problem = self._name_problems(
            interaction.guild_id or 0,
            name,
            scope,
            author_id=interaction.user.id,
        )
        if problem:
            raise ValueError(problem)
        definition = new_definition(
            name,
            description=values.get("description", ""),
            scope=scope,
            guild_id=interaction.guild_id,
            author_id=interaction.user.id,
        )
        draft = self._new_session_from_interaction(interaction, definition)
        view = self._builder_view(draft)
        if not interaction.response.is_done():
            try:
                await interaction.response.edit_message(view=view)
                return
            except discord.HTTPException:
                logger.debug("could not edit the intro card", exc_info=True)
        if interaction.message is not None:
            await interaction.message.edit(view=view)
        else:
            await interaction.followup.send(view=view)

    def _new_session_from_interaction(
        self, interaction: discord.Interaction, definition: dict
    ) -> Session:
        # A fake context is not enough for test runs, so build one from the
        # interaction message when possible and fall back to a light shim.
        context = _InteractionContext(interaction)
        session = Session(
            definition=definition,
            author_id=interaction.user.id,
            guild_id=interaction.guild_id or 0,
            channel_id=interaction.channel_id or 0,
            ctx=context,
            original_key=None,
        )
        return session

    # -- blocks --------------------------------------------------------

    def _action_fields(
        self, kind: str, block: dict | None = None
    ) -> list[dict[str, Any]]:
        """The shared form for member actions, with only its extra field added."""
        current = block or {}
        fields: list[dict[str, Any]] = [
            {
                "key": "target",
                "label": "User" if kind == "unban_member" else "Member",
                "placeholder": "@mention, ID, name or {arg0}",
                "required": True,
                "max_length": MAX_ACTION_TARGET,
                "default": current.get("target") or "{arg0}",
            }
        ]
        if kind == "rename_member":
            fields.append(
                {
                    "key": "nickname",
                    "label": "New nickname (blank resets)",
                    "required": False,
                    "max_length": MAX_NICKNAME,
                    "default": current.get("nickname") or "",
                }
            )
        elif kind in ("add_role", "remove_role"):
            fields.append(
                {
                    "key": "role",
                    "label": "Role name or ID",
                    "placeholder": "Moderator",
                    "required": True,
                    "max_length": MAX_ROLE_TEXT,
                    "default": current.get("role") or "",
                }
            )
        elif kind in ("timeout_member", "jail_member"):
            fields.append(
                {
                    "key": "duration",
                    "label": (
                        "Duration (30m, 2h, 7d)"
                        if kind == "timeout_member"
                        else "Duration (blank = until released)"
                    ),
                    "placeholder": "10m",
                    "required": kind == "timeout_member",
                    "max_length": MAX_DURATION_TEXT,
                    "default": current.get("duration") or (
                        "10m" if kind == "timeout_member" else ""
                    ),
                }
            )
        fields.append(
            {
                "key": "reason",
                "label": "Reason (optional)",
                "style": discord.TextStyle.paragraph,
                "required": False,
                "max_length": MAX_ACTION_REASON,
                "default": current.get("reason") or "",
            }
        )
        return fields

    def _roulette_fields(
        self, block: dict | None = None
    ) -> list[dict[str, Any]]:
        current = block or {}
        return [
            {
                "key": "title",
                "label": "Embed title",
                "required": False,
                "max_length": 256,
                "default": current.get("title") or "",
            },
            {
                "key": "description",
                "label": "Embed description",
                "style": discord.TextStyle.paragraph,
                "required": False,
                "max_length": 4_000,
                "default": current.get("description") or "",
                "placeholder": "React to enter! {countdown}s left. Winner: {winner}",
            },
            {
                "key": "color",
                "label": "Colour (hex)",
                "required": False,
                "max_length": 7,
                "default": current.get("color") or "2B2D31",
            },
            {
                "key": "emoji",
                "label": "Reaction emoji",
                "required": False,
                "max_length": 100,
                "default": current.get("emoji") or "🎲",
            },
            {
                "key": "seconds",
                "label": "Countdown seconds (3-120)",
                "required": True,
                "max_length": 3,
                "default": str(current.get("seconds") or 20),
            },
        ]

    def _add_modal(self, session: Session, kind: str) -> BuilderModal:
        if kind == "message":
            fields = [
                {
                    "key": "text",
                    "label": "Message",
                    "style": discord.TextStyle.paragraph,
                    "placeholder": "Hello {author}! You said: {args}",
                    "max_length": MAX_TEXT,
                    "default": "",
                }
            ]
            title = "Add: message"
        elif kind == "embed":
            fields = [
                {"key": "title", "label": "Title", "required": False, "max_length": 256, "default": ""},
                {
                    "key": "description",
                    "label": "Description",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": 4_000,
                    "default": "",
                },
                {"key": "color", "label": "Colour (hex)", "required": False, "max_length": 7, "default": "2B2D31"},
                {"key": "footer", "label": "Footer", "required": False, "max_length": 2_048, "default": ""},
                {
                    "key": "fields",
                    "label": "Fields — one per line: Name | Value",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": 2_000,
                    "default": "",
                },
            ]
            title = "Add: embed"
        elif kind == "if_arg":
            fields = [
                {"key": "index", "label": "Which word (1 = first)", "required": True, "max_length": 2, "default": "1"},
                {"key": "value", "label": "Must equal", "required": True, "max_length": 200, "default": ""},
            ]
            title = "Add: if a word matches"
        elif kind == "if_contains":
            fields = [
                {"key": "value", "label": "Message must contain", "required": True, "max_length": 200, "default": ""}
            ]
            title = "Add: if the message contains"
        elif kind == "if_role":
            fields = [
                {"key": "value", "label": "Role name or ID", "required": True, "max_length": 100, "default": ""}
            ]
            title = "Add: if the author has a role"
        elif kind == "if_var":
            fields = [
                {"key": "name", "label": "Variable", "required": True, "max_length": 32, "default": "mode"},
                {"key": "value", "label": "Must equal", "required": True, "max_length": 200, "default": ""},
            ]
            title = "Add: if a variable matches"
        elif kind == "set":
            fields = [
                {"key": "name", "label": "Variable name", "required": True, "max_length": 32, "default": "mode"},
                {
                    "key": "value",
                    "label": "Value",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": MAX_TEXT,
                    "default": "",
                },
            ]
            title = "Add: set a variable"
        elif kind == "request":
            fields = [
                {"key": "url", "label": "URL (http or https)", "required": True, "max_length": 1_000, "default": "https://"},
                {"key": "method", "label": "Method: GET or POST", "required": True, "max_length": 4, "default": "GET"},
                {
                    "key": "body",
                    "label": "POST body (optional)",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": MAX_TEXT,
                    "default": "",
                },
                {"key": "save", "label": "Save result as variable", "required": False, "max_length": 32, "default": "response"},
            ]
            title = "Add: HTTP request"
        elif kind == "json":
            fields = [
                {
                    "key": "source",
                    "label": "Response variable",
                    "required": True,
                    "max_length": 32,
                    "default": "response",
                },
                {
                    "key": "path",
                    "label": "JSON path",
                    "placeholder": "recenttracks.track.0.name",
                    "required": True,
                    "max_length": MAX_JSON_PATH,
                    "default": "",
                },
                {
                    "key": "save",
                    "label": "Save as variable",
                    "required": True,
                    "max_length": 32,
                    "default": "name",
                },
            ]
            title = "Add: extract from JSON"
        elif kind in ACTION_BLOCKS:
            fields = self._action_fields(kind)
            title = f"Add: {ACTION_BLOCKS[kind][1].lower()}"
        elif kind == "jail_roulette":
            fields = self._roulette_fields()
            title = "Add: jail roulette"
        else:  # delay
            fields = [
                {"key": "seconds", "label": f"Seconds (0-{MAX_DELAY:g})", "required": True, "max_length": 4, "default": "1"}
            ]
            title = "Add: wait"
        return BuilderModal(
            title=title,
            fields=fields,
            session=session,
            handler=functools.partial(self._on_add_submit, kind=kind),
        )

    async def _on_add_select(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: list[str],
    ) -> None:
        if not await self._owns(interaction, session):
            return
        choice = values[0]
        if choice == "settings":
            await interaction.response.send_modal(self._settings_modal(session))
            return
        if len(self._blocks(session)) >= MAX_BLOCKS:
            await self._fail(
                interaction, f"This list already has the maximum of {MAX_BLOCKS} blocks."
            )
            return
        await interaction.response.send_modal(self._add_modal(session, choice))

    async def _on_add_submit(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: dict[str, str],
        *,
        kind: str,
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        if len(blocks) >= MAX_BLOCKS:
            raise ValueError(f"This list already has the maximum of {MAX_BLOCKS} blocks.")
        block = make_block(kind, values)
        blocks.append(block)
        session.selected = len(blocks) - 1
        session.panel = "blocks"
        await self._refresh_modal(interaction, session)

    def _edit_modal(self, session: Session, block: dict) -> BuilderModal:
        kind = block.get("type")
        if kind == "message":
            fields = [
                {
                    "key": "text",
                    "label": "Message",
                    "style": discord.TextStyle.paragraph,
                    "required": True,
                    "max_length": MAX_TEXT,
                    "default": block.get("text") or "",
                }
            ]
            target = "message"
        elif kind == "embed":
            fields = [
                {"key": "title", "label": "Title", "required": False, "max_length": 256, "default": block.get("title") or ""},
                {
                    "key": "description",
                    "label": "Description",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": 4_000,
                    "default": block.get("description") or "",
                },
                {"key": "color", "label": "Colour (hex)", "required": False, "max_length": 7, "default": block.get("color") or "2B2D31"},
                {"key": "footer", "label": "Footer", "required": False, "max_length": 2_048, "default": block.get("footer") or ""},
                {
                    "key": "fields",
                    "label": "Fields — one per line: Name | Value",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": 2_000,
                    "default": "\n".join(
                        f"{field.get('name')} | {field.get('value')}"
                        for field in block.get("fields") or []
                    ),
                },
            ]
            target = "embed"
        elif kind == "if":
            fields = [
                {
                    "key": "condition",
                    "label": "Condition",
                    "style": discord.TextStyle.paragraph,
                    "required": True,
                    "max_length": 300,
                    "default": condition_expression(block.get("condition") or {}),
                    "placeholder": "arg 1 == hello",
                }
            ]
            return BuilderModal(
                title="Edit: condition",
                fields=fields,
                session=session,
                handler=functools.partial(self._on_edit_submit, kind="if_expr"),
            )
        elif kind == "set":
            fields = [
                {"key": "name", "label": "Variable name", "required": True, "max_length": 32, "default": block.get("name") or ""},
                {
                    "key": "value",
                    "label": "Value",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": MAX_TEXT,
                    "default": block.get("value") or "",
                },
            ]
            target = "set"
        elif kind == "request":
            fields = [
                {"key": "url", "label": "URL (http or https)", "required": True, "max_length": 1_000, "default": block.get("url") or ""},
                {"key": "method", "label": "Method: GET or POST", "required": True, "max_length": 4, "default": block.get("method") or "GET"},
                {
                    "key": "body",
                    "label": "POST body (optional)",
                    "style": discord.TextStyle.paragraph,
                    "required": False,
                    "max_length": MAX_TEXT,
                    "default": block.get("body") or "",
                },
                {"key": "save", "label": "Save result as variable", "required": False, "max_length": 32, "default": block.get("save") or ""},
            ]
            target = "request"
        elif kind == "json":
            fields = [
                {"key": "source", "label": "Response variable", "required": True, "max_length": 32, "default": block.get("source") or "response"},
                {
                    "key": "path",
                    "label": "JSON path",
                    "required": True,
                    "max_length": MAX_JSON_PATH,
                    "default": block.get("path") or "",
                    "placeholder": "recenttracks.track.0.name",
                },
                {"key": "save", "label": "Save as variable", "required": True, "max_length": 32, "default": block.get("save") or "name"},
            ]
            target = "json"
        elif kind in ACTION_BLOCKS:
            fields = self._action_fields(kind, block)
            target = kind
        elif kind == "jail_roulette":
            fields = self._roulette_fields(block)
            target = "jail_roulette"
        elif kind == "delay":
            fields = [
                {
                    "key": "seconds",
                    "label": f"Seconds (0-{MAX_DELAY:g})",
                    "required": True,
                    "max_length": 4,
                    "default": f"{float(block.get('seconds') or 0):g}",
                }
            ]
            target = "delay"
        else:
            raise ValueError("That block cannot be edited.")
        title = (
            ACTION_BLOCKS[target][1]
            if target in ACTION_BLOCKS
            else "Jail roulette"
            if target == "jail_roulette"
            else target
        )
        return BuilderModal(
            title=f"Edit: {title}",
            fields=fields,
            session=session,
            handler=functools.partial(self._on_edit_submit, kind=target),
        )

    async def _on_block_select(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: list[str],
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        try:
            session.selected = int(values[0])
        except (TypeError, ValueError):
            session.selected = None
        if session.selected is not None and not 0 <= session.selected < len(blocks):
            session.selected = None
        session.panel = "blocks"
        await self._refresh(interaction, session)

    async def _on_edit_block(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        if session.selected is None or not 0 <= session.selected < len(blocks):
            await self._fail(interaction, "Select a block first.")
            return
        await interaction.response.send_modal(
            self._edit_modal(session, blocks[session.selected])
        )

    async def _on_edit_submit(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: dict[str, str],
        *,
        kind: str,
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        if session.selected is None or not 0 <= session.selected < len(blocks):
            raise ValueError("That block is no longer there.")
        blocks[session.selected] = update_block(blocks[session.selected], kind, values)
        await self._refresh_modal(interaction, session)

    async def _on_delete_block(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        if session.selected is None or not 0 <= session.selected < len(blocks):
            await self._fail(interaction, "Select a block first.")
            return
        blocks.pop(session.selected)
        session.selected = None
        await self._refresh(interaction, session)

    async def _on_move_block(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        *,
        direction: int,
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        index = session.selected
        if index is None or not 0 <= index < len(blocks):
            await self._fail(interaction, "Select a block first.")
            return
        target = index + (-1 if direction < 0 else 1)
        if not 0 <= target < len(blocks):
            return
        blocks[index], blocks[target] = blocks[target], blocks[index]
        session.selected = target
        await self._refresh(interaction, session)

    async def _on_open_branch(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        if session.selected is None or not 0 <= session.selected < len(blocks):
            await self._fail(interaction, "Select an If block first.")
            return
        if blocks[session.selected].get("type") != "if":
            await self._fail(interaction, "Only If blocks have branches.")
            return
        session.panel = "branch"
        await self._refresh(interaction, session)

    async def _on_branch_side(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        *,
        side: str,
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        index = session.selected
        if index is None or not 0 <= index < len(blocks):
            await self._fail(interaction, "That block is no longer there.")
            return
        session.path.append(("branch", index, side))
        session.selected = None
        session.panel = "blocks"
        await self._refresh(interaction, session)

    async def _on_branch_back(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        session.panel = "blocks"
        await self._refresh(interaction, session)

    async def _on_back(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        if session.path:
            session.path.pop()
        session.selected = None
        session.panel = "blocks"
        await self._refresh(interaction, session)

    async def _on_close(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        try:
            await interaction.response.edit_message(view=self._closed_view(session))
        except discord.HTTPException:
            pass

    # -- settings ------------------------------------------------------

    def _settings_modal(self, session: Session) -> BuilderModal:
        definition = session.definition
        return BuilderModal(
            title="Name & scope",
            fields=[
                {
                    "key": "name",
                    "label": "Command name",
                    "required": True,
                    "max_length": 32,
                    "default": definition["name"],
                },
                {
                    "key": "description",
                    "label": "Description",
                    "required": False,
                    "max_length": 100,
                    "default": definition.get("description") or "",
                },
                {
                    "key": "scope",
                    "label": "Scope: user, guild or global",
                    "required": True,
                    "max_length": 6,
                    "default": definition.get("scope") or "guild",
                },
            ],
            session=session,
            handler=self._on_settings_submit,
        )

    async def _on_settings_submit(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: dict[str, str],
    ) -> None:
        if not await self._owns(interaction, session):
            return
        scope = values.get("scope", "guild").strip().lower()
        if scope not in ("user", "guild", "global"):
            raise ValueError("The scope must be `user`, `guild` or `global`.")
        name = values.get("name", "").strip().lower()
        problem = self._name_problems(
            session.guild_id,
            name,
            scope,
            author_id=session.author_id,
            original_key=session.original_key,
        )
        if problem:
            raise ValueError(problem)
        creator = int(session.definition.get("created_by") or 0)
        if scope == "user" and creator != session.author_id:
            raise ValueError(
                "Only the command's creator can turn it into a personal command."
            )
        session.definition["name"] = name
        session.definition["description"] = values.get("description", "").strip()
        session.definition["scope"] = scope
        session.definition["guild_id"] = (
            session.guild_id if scope == "guild" else None
        )
        await self._refresh_modal(interaction, session)

    # -- subcommands ---------------------------------------------------

    async def _on_subcommands_panel(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        session.panel = "subcommands"
        session.selected_sub = None
        session.path = []
        await self._refresh(interaction, session)

    async def _on_sub_select(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: list[str],
    ) -> None:
        if not await self._owns(interaction, session):
            return
        session.selected_sub = values[0]
        await self._refresh(interaction, session)

    async def _on_sub_add(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        if len(session.definition.get("subcommands") or {}) >= MAX_SUBCOMMANDS:
            await self._fail(
                interaction, f"At most {MAX_SUBCOMMANDS} subcommands are supported."
            )
            return
        await interaction.response.send_modal(
            BuilderModal(
                title="Add a subcommand",
                session=session,
                handler=self._on_sub_add_submit,
                fields=[
                    {
                        "key": "name",
                        "label": "Subcommand name",
                        "required": True,
                        "max_length": 32,
                        "default": "",
                    },
                    {
                        "key": "description",
                        "label": "Description",
                        "required": False,
                        "max_length": 100,
                        "default": "",
                    },
                ],
            )
        )

    async def _on_sub_add_submit(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: dict[str, str],
    ) -> None:
        if not await self._owns(interaction, session):
            return
        name = values.get("name", "").strip().lower()
        if not NAME_RE.match(name):
            raise ValueError("Subcommand names are 1-32 characters of a-z, 0-9, _ or -.")
        subcommands = session.definition.setdefault("subcommands", {})
        if name in subcommands:
            raise ValueError(f"There is already a subcommand called `{name}`.")
        subcommands[name] = {
            "description": values.get("description", "").strip(),
            "blocks": [],
        }
        session.path = [("sub", name)]
        session.selected = None
        session.panel = "blocks"
        await self._refresh_modal(interaction, session)

    async def _on_sub_edit(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        name = session.selected_sub
        if name not in (session.definition.get("subcommands") or {}):
            await self._fail(interaction, "Select a subcommand first.")
            return
        session.path = [("sub", name)]
        session.selected = None
        session.panel = "blocks"
        await self._refresh(interaction, session)

    async def _on_sub_delete(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        name = session.selected_sub
        subcommands = session.definition.get("subcommands") or {}
        if name not in subcommands:
            await self._fail(interaction, "Select a subcommand first.")
            return
        del subcommands[name]
        session.selected_sub = None
        await self._refresh(interaction, session)

    async def _on_panel_back(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        *,
        panel: str,
    ) -> None:
        if not await self._owns(interaction, session):
            return
        session.panel = panel
        await self._refresh(interaction, session)

    # -- listener ------------------------------------------------------

    async def _on_listener_panel(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        session.panel = "listener"
        await self._refresh(interaction, session)

    async def _on_listener_configure(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        listener = session.definition.get("listener") or {}
        await interaction.response.send_modal(
            BuilderModal(
                title="Listener",
                session=session,
                handler=self._on_listener_submit,
                fields=[
                    {
                        "key": "contains",
                        "label": "Keyword to look for",
                        "required": True,
                        "max_length": 100,
                        "default": listener.get("contains") or "",
                    },
                    {
                        "key": "channel",
                        "label": "Channel ID (blank for any channel)",
                        "required": False,
                        "max_length": 24,
                        "default": str(listener.get("channel_id") or ""),
                    },
                ],
            )
        )

    async def _on_listener_submit(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        values: dict[str, str],
    ) -> None:
        if not await self._owns(interaction, session):
            return
        contains = values.get("contains", "").strip()
        if not contains:
            raise ValueError("The listener needs a keyword to look for.")
        channel = values.get("channel", "").strip()
        channel_id: int | None = None
        if channel:
            try:
                channel_id = int(channel)
            except ValueError as error:
                raise ValueError("The channel must be an ID, or left blank.") from error
        session.definition["listener"] = {
            "enabled": True,
            "contains": contains,
            "channel_id": channel_id,
        }
        session.panel = "listener"
        await self._refresh_modal(interaction, session)

    async def _on_listener_toggle(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        listener = session.definition.get("listener") or {}
        if listener.get("enabled"):
            listener["enabled"] = False
            session.definition["listener"] = listener
            await self._refresh(interaction, session)
            return
        if not listener.get("contains"):
            await interaction.response.send_modal(
                BuilderModal(
                    title="Listener",
                    session=session,
                    handler=self._on_listener_submit,
                    fields=[
                        {
                            "key": "contains",
                            "label": "Keyword to look for",
                            "required": True,
                            "max_length": 100,
                            "default": "",
                        },
                        {
                            "key": "channel",
                            "label": "Channel ID (blank for any channel)",
                            "required": False,
                            "max_length": 24,
                            "default": "",
                        },
                    ],
                )
            )
            return
        listener["enabled"] = True
        session.definition["listener"] = listener
        await self._refresh(interaction, session)

    # -- save / test ---------------------------------------------------

    async def _on_save(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        if not _may_use_builder(self.bot, interaction.user):
            await self._fail(
                interaction,
                "You no longer have builder access. Ask an admin to allow you "
                f"again with `{PREFIX}admin builder allow`.",
            )
            return
        definition = session.definition
        problems = validate_definition(definition)
        if problems:
            await self._fail(
                interaction,
                "Can't save yet:\n" + "\n".join(f"• {problem}" for problem in problems[:6]),
            )
            return
        if self.bot.get_command(definition["name"]) is not None:
            await self._fail(
                interaction,
                f"`{definition['name']}` is already a bot command. Rename it first.",
            )
            return
        new_key = definition_key(definition)
        if new_key != session.original_key and self.store.key_exists(new_key):
            await self._fail(
                interaction,
                "Another built command already uses that name in this scope.",
            )
            return
        definition["updated_at"] = time.time()
        await self.store.upsert(definition)
        if session.original_key and session.original_key != new_key:
            await self.store.remove_key(session.original_key)
        session.original_key = new_key
        try:
            await interaction.response.edit_message(view=self._saved_view(session))
        except discord.HTTPException:
            logger.debug("could not show the saved card", exc_info=True)

    async def _on_test(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        blocks = self._blocks(session)
        if not blocks:
            await self._fail(interaction, "Add a block to this list before testing.")
            return
        try:
            await interaction.response.send_message(
                "▶️ Running this list with `hello world` as the arguments…",
                ephemeral=True,
            )
        except discord.HTTPException:
            return
        runner = Runner(session.ctx, args=["hello", "world"])
        try:
            await runner.run(blocks)
        except Exception as error:
            logger.exception("builder test run failed")
            await interaction.followup.send(
                f"❌ The test run failed: {error}", ephemeral=True
            )
        else:
            await interaction.followup.send("✅ Test run finished.", ephemeral=True)

    async def _on_keep_editing(
        self, interaction: discord.Interaction, session: Session | None
    ) -> None:
        if not await self._owns(interaction, session):
            return
        try:
            await interaction.response.edit_message(view=self._builder_view(session))
        except discord.HTTPException:
            pass

    # -- commands ------------------------------------------------------

    @commands.group(
        name="buildcommand",
        aliases=["commandbuilder"],
        description="Build a custom command in chat.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.check(builder_permission)
    async def buildcommand(self, ctx: commands.Context) -> None:
        """Open the interactive command builder."""
        await ctx.send(view=self._intro_view())

    @buildcommand.command(name="new", aliases=["create"])
    @commands.guild_only()
    @commands.check(builder_permission)
    async def buildcommand_new(
        self, ctx: commands.Context, name: str, scope: str = "guild"
    ) -> None:
        """Start a new command. ``scope`` is user, guild (default) or global."""
        await self.store.load()
        scope = scope.strip().lower()
        if scope not in ("user", "guild", "global"):
            await self._error(ctx, "The scope must be `user`, `guild` or `global`.")
            return
        name = name.strip().lower()
        problem = self._name_problems(
            ctx.guild.id, name, scope, author_id=ctx.author.id
        )
        if problem:
            await self._error(ctx, problem)
            return
        definition = new_definition(
            name,
            scope=scope,
            guild_id=ctx.guild.id,
            author_id=ctx.author.id,
        )
        session = self._new_session(ctx, definition)
        await ctx.send(view=self._builder_view(session))

    @buildcommand.command(name="edit", aliases=["change"])
    @commands.guild_only()
    @commands.check(builder_permission)
    async def buildcommand_edit(self, ctx: commands.Context, *, name: str) -> None:
        """Open a command: your personal ones first, then this server, then global."""
        await self.store.load()
        definition = self.store.find(
            ctx.guild.id, name.strip().lower(), ctx.author.id
        )
        if definition is None:
            await self._error(
                ctx,
                f"I couldn't find a built command called `{name.strip().lower()}` "
                f"for you. See `{PREFIX}buildcommand list`.",
            )
            return
        if not await self._can_manage(ctx, definition):
            await self._error(
                ctx,
                "That personal command belongs to someone else, so only its author "
                "can edit it."
                if definition.get("scope") == "user"
                else "That command is global and was created by another admin, so "
                "only they (or a bot owner) can edit it.",
            )
            return
        session = self._new_session(
            ctx, definition, original_key=definition_key(definition)
        )
        await ctx.send(view=self._builder_view(session))

    @buildcommand.command(name="list", aliases=["ls", "show"])
    @commands.guild_only()
    @commands.check(builder_permission)
    async def buildcommand_list(self, ctx: commands.Context) -> None:
        """List your personal commands, this server's, and every global one."""
        await self.store.load()
        definitions = self.store.definitions_for(ctx.guild.id, ctx.author.id)
        personal = [item for item in definitions if item["scope"] == "user"]
        local = [item for item in definitions if item["scope"] == "guild"]
        global_ = [item for item in definitions if item["scope"] == "global"]
        lines = ["# 🧱 Built commands"]
        if not definitions:
            lines.append(
                "No built commands yet. Run "
                f"`{PREFIX}buildcommand` to make one."
            )
        if personal:
            lines.append(f"\n**Your personal commands** ({len(personal)})")
            for definition in personal:
                listener = " · 👂" if (definition.get("listener") or {}).get("enabled") else ""
                lines.append(
                    f"• `{PREFIX}{definition['name']}` — {self._describe(definition)}{listener}"
                )
        if local:
            lines.append(f"\n**This server** ({len(local)})")
            for definition in local:
                listener = " · 👂" if (definition.get("listener") or {}).get("enabled") else ""
                lines.append(
                    f"• `{PREFIX}{definition['name']}` — {self._describe(definition)}{listener}"
                )
        if global_:
            lines.append(f"\n**Global** ({len(global_)})")
            for definition in global_:
                listener = " · 👂" if (definition.get("listener") or {}).get("enabled") else ""
                lines.append(
                    f"• `{PREFIX}{definition['name']}` — {self._describe(definition)}{listener}"
                )
        lines.append(
            f"\n-# `{PREFIX}buildcommand edit <name>` · "
            f"`{PREFIX}buildcommand remove <name>` · administrators or "
            "allowed builders only"
        )
        body = "\n".join(lines)
        if len(body) > 3_900:
            body = body[:3_900].rsplit("\n", 1)[0] + "\n-# … list shortened."
        await ctx.send(
            view=SimpleLayout(
                self._box(EMBED_COLOR, discord.ui.TextDisplay(body)),
                timeout=VIEW_TIMEOUT,
            )
        )

    @buildcommand.command(name="remove", aliases=["delete", "rm"])
    @commands.guild_only()
    @commands.check(builder_permission)
    async def buildcommand_remove(self, ctx: commands.Context, *, name: str) -> None:
        """Delete a built command after a confirmation."""
        await self.store.load()
        definition = self.store.find(
            ctx.guild.id, name.strip().lower(), ctx.author.id
        )
        if definition is None:
            await self._error(ctx, f"I couldn't find a built command called `{name}`.")
            return
        if not await self._can_manage(ctx, definition):
            await self._error(
                ctx,
                "That personal command belongs to someone else, so only its author "
                "can remove it."
                if definition.get("scope") == "user"
                else "That command is global and was created by another admin, so "
                "only they (or a bot owner) can remove it.",
            )
            return
        scope = {"user": "your personal commands", "global": "global"}.get(
            definition["scope"], "this server"
        )
        container = self._box(
            EMBED_ERROR,
            discord.ui.TextDisplay(
                f"# 🗑️ Remove `{PREFIX}{definition['name']}`?\n"
                f"-# {scope} · {self._describe(definition)}\n\n"
                "This deletes the command and its blocks. It cannot be undone."
            ),
        )
        row = discord.ui.ActionRow()
        row.add_item(
            HandlerButton(
                functools.partial(
                    self._on_remove_confirm,
                    definition=definition,
                    requester_id=ctx.author.id,
                ),
                None,
                style=discord.ButtonStyle.danger,
                label="Delete command",
                emoji="🗑️",
            )
        )
        row.add_item(
            HandlerButton(
                functools.partial(self._on_remove_cancel, requester_id=ctx.author.id),
                None,
                style=discord.ButtonStyle.secondary,
                label="Cancel",
            )
        )
        container.add_item(row)
        await ctx.send(view=SimpleLayout(container, timeout=300))

    async def _on_remove_confirm(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        *,
        definition: dict,
        requester_id: int,
    ) -> None:
        if interaction.user.id != requester_id:
            await self._fail(interaction, "Run the remove command yourself to confirm it.")
            return
        await self.store.remove(definition)
        container = self._box(
            EMBED_SUCCESS,
            discord.ui.TextDisplay(
                f"# ✅ Removed `{PREFIX}{definition['name']}`\n"
                "-# It stopped working as soon as this was deleted."
            ),
        )
        try:
            await interaction.response.edit_message(
                view=SimpleLayout(container, timeout=60)
            )
        except discord.HTTPException:
            pass

    async def _on_remove_cancel(
        self,
        interaction: discord.Interaction,
        session: Session | None,
        *,
        requester_id: int,
    ) -> None:
        if interaction.user.id != requester_id:
            await self._fail(interaction, "Run the remove command yourself to cancel it.")
            return
        container = self._box(
            EMBED_COLOR,
            discord.ui.TextDisplay("# ↩️ Cancelled\n-# Nothing was removed."),
        )
        try:
            await interaction.response.edit_message(
                view=SimpleLayout(container, timeout=60)
            )
        except discord.HTTPException:
            pass

    # -- dispatcher ----------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Run built commands and keyword listeners for guild messages."""
        if message.author.bot or message.guild is None:
            return
        try:
            ctx = await self.bot.get_context(message)
        except Exception:
            logger.debug("could not build a context for a builder message", exc_info=True)
            return
        if ctx.command is not None:
            return
        if await self._run_built_command(message, ctx):
            return
        await self._run_listeners(message, ctx)

    async def _run_built_command(
        self, message: discord.Message, ctx: commands.Context
    ) -> bool:
        prefix = ctx.prefix
        if not prefix or not message.content.startswith(prefix):
            return False
        words = message.content[len(prefix):].split()
        if not words:
            return False
        name = words[0].lower()
        definition = self.store.find(message.guild.id, name, message.author.id)
        if definition is None:
            return False
        if definition.get("scope") == "user":
            # A personal command belongs to its author, admin or not. Nobody
            # else ever resolves it, because `find` is given the author's ID.
            permitted = int(definition.get("created_by") or 0) == message.author.id
        else:
            permitted = has_required_permission(definition, message.author)
        if not permitted:
            if definition.get("scope") == "user":
                detail = "only its author can run it"
            elif required_permission(definition) == "administrator":
                detail = "only administrators can run it"
            else:
                detail = (
                    f"only members with **{permission_label(definition)}** can run it"
                )
            await ctx.send(
                f"🔒 `{prefix}{name}` is a built command — {detail}."
            )
            return True

        subcommands = definition.get("subcommands") or {}
        blocks = definition.get("blocks") or []
        args = words[1:]
        if args and args[0].lower() in subcommands:
            sub = subcommands[args[0].lower()]
            blocks = sub.get("blocks") or []
            args = args[1:]
        elif subcommands and not blocks:
            listing = " · ".join(
                f"`{prefix}{name} {sub_name}`" for sub_name in list(subcommands)[:10]
            )
            await ctx.send(f"`{prefix}{name}` has subcommands: {listing}")
            return True
        if not blocks:
            await ctx.send(
                f"`{prefix}{name}` has no blocks yet. An administrator can add "
                f"some with `{PREFIX}buildcommand edit {name}`."
            )
            return True

        key = (message.guild.id, message.author.id, definition_key(definition))
        now = time.monotonic()
        if now - self._run_last.get(key, 0.0) < RUN_COOLDOWN:
            return True
        self._run_last[key] = now
        if len(self._run_last) > 500:
            cutoff = now - 60
            self._run_last = {k: v for k, v in self._run_last.items() if v >= cutoff}

        runner = Runner(ctx, args=args)
        try:
            await runner.run(blocks)
        except Exception:
            logger.exception("built command %s failed", name)
            await ctx.send(
                f"⚠️ `{prefix}{name}` hit an error while running. An administrator "
                f"can test it with `{PREFIX}buildcommand edit {name}`."
            )
        return True

    async def _run_listeners(
        self, message: discord.Message, ctx: commands.Context
    ) -> None:
        content = message.content.lower()
        prefix = ctx.prefix
        invocation = ""
        if prefix and message.content.startswith(prefix):
            words = message.content[len(prefix):].split()
            invocation = words[0].lower() if words else ""
        for definition in self.store.definitions_for(
            message.guild.id, message.author.id
        ):
            if definition.get("scope") == "user" and int(
                definition.get("created_by") or 0
            ) != message.author.id:
                continue
            if definition.get("scope") != "user" and not has_required_permission(
                definition, message.author
            ):
                continue
            listener = definition.get("listener") or {}
            if not listener.get("enabled") or not listener.get("contains"):
                continue
            channel_id = listener.get("channel_id")
            if channel_id and int(channel_id) != message.channel.id:
                continue
            needle = str(listener["contains"]).lower()
            if needle not in content:
                continue
            if invocation and invocation == definition["name"]:
                continue
            blocks = definition.get("blocks") or []
            if not blocks:
                continue
            key = (message.guild.id, definition_key(definition), message.channel.id)
            now = time.monotonic()
            if now - self._listener_last.get(key, 0.0) < LISTENER_COOLDOWN:
                continue
            self._listener_last[key] = now
            if len(self._listener_last) > 500:
                cutoff = now - 60
                self._listener_last = {
                    k: v for k, v in self._listener_last.items() if v >= cutoff
                }
            runner = Runner(ctx, args=message.content.split())
            try:
                await runner.run(blocks)
            except Exception:
                logger.exception(
                    "listener for built command %s failed", definition["name"]
                )

    # -- errors --------------------------------------------------------

    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, (commands.CheckFailure, commands.NoPrivateMessage)):
            await self._error(
                ctx,
                "Only server administrators, or users an admin allowed with "
                f"`{PREFIX}admin builder allow`, can use the command builder.",
            )
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await self._error(
                ctx,
                f"That command needs more. Try `{PREFIX}buildcommand` for the "
                "builder or `list` for saved commands.",
            )
            return
        if isinstance(error, commands.BadArgument):
            await self._error(ctx, str(error))
            return
        logger.exception("command builder command failed", exc_info=error)
        await self._error(ctx, "Something went wrong. Try again in a moment.")


class _InteractionContext:
    """The small part of ``commands.Context`` the runner needs.

    A builder started from a button has no prefix ``Context``; its test runs
    still need somewhere to send. This shim mirrors the attributes the runner
    reads and forwards ``send`` to the interaction's channel.
    """

    def __init__(self, interaction: discord.Interaction) -> None:
        self.bot = interaction.client
        self.author = interaction.user
        self.guild = interaction.guild
        self.channel = interaction.channel
        self.message = interaction.message
        self.prefix = PREFIX

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        if self.channel is not None:
            return await self.channel.send(*args, **kwargs)
        return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CommandBuilder(bot))
