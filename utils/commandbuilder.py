"""Storage, validation and execution for the chat command builder.

Definitions are plain JSON, so ``data/commandbuilder.json`` can be inspected or
backed up without touching code. The cog in ``cogs/commandbuilder.py`` owns the
interactive editor; this module owns the rules (what a block is allowed to say)
and the runner (what a saved block actually does).

A definition looks like::

    {
        "name": "test",
        "description": "A command built in chat",
        "scope": "user" | "guild" | "global",
        "guild_id": 123 or None (personal and global commands have none),
        "created_by": 456,
        "created_at": 1700000000.0,
        "updated_at": 1700000000.0,
        "required_permission": "administrator",
        "blocks": [...],
        "subcommands": {"check": {"description": "...", "blocks": [...]}},
        "listener": {"enabled": False, "contains": "", "channel_id": None}
    }

Blocks run top to bottom. Messages, embed text and HTTP fields support
``{author}``, ``{guild}``, ``{channel}``, ``{args}``, ``{arg0}``,
``{var:name}``, ``{prefix}``, ``{now}`` and a few dotted forms of the same
placeholders. Any variable can also be written directly as ``{name}``; the
roulette block uses ``{winner}``, ``{tried}`` and ``{countdown}`` this way
(see :func:`interpolate`).
"""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import logging
import os
import random
import re
import socket
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import aiohttp
import discord
from discord.ext import commands

logger = logging.getLogger("slimey.commandbuilder")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "data" / "commandbuilder.json"

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
VAR_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
TOKEN_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9_.:]*)\}")

MAX_BLOCKS = 20
MAX_SUBCOMMANDS = 10
MAX_DEPTH = 3
MAX_EXECUTED = 100
MAX_TEXT = 2_000
MAX_EMBED_DESCRIPTION = 4_000
MAX_FIELDS = 10
MAX_COMMANDS = 25
MAX_HTTP_BYTES = 20_000
MAX_HTTP_URL = 1_000
MAX_JSON_PATH = 300
HTTP_TIMEOUT = 8
MAX_DELAY = 5.0
MIN_ROULETTE_SECONDS = 3
MAX_ROULETTE_SECONDS = 120
RUN_DEADLINE = 180.0

#: Who a command belongs to: its author, one server, or every server.
SCOPES = ("user", "guild", "global")

#: Permissions an admin can require before a guild or global command runs.
#: The values are ``discord.Permissions`` attribute names, except for
#: ``everyone``, which means no permission check at all.
PERMISSIONS: dict[str, str] = {
    "administrator": "Administrator",
    "manage_guild": "Manage Server",
    "manage_roles": "Manage Roles",
    "manage_channels": "Manage Channels",
    "manage_messages": "Manage Messages",
    "manage_nicknames": "Manage Nicknames",
    "kick_members": "Kick Members",
    "ban_members": "Ban Members",
    "moderate_members": "Timeout Members",
    "manage_events": "Manage Events",
    "manage_threads": "Manage Threads",
    "manage_webhooks": "Manage Webhooks",
    "mention_everyone": "Mention Everyone",
    "send_messages": "Send Messages",
    "read_message_history": "Read Message History",
    "everyone": "Everyone",
}
DEFAULT_PERMISSION = "administrator"

#: Action blocks: value -> (emoji, label, description).
ACTION_BLOCKS: dict[str, tuple[str, str, str]] = {
    "rename_member": ("✏️", "Rename member", "Change a member's nickname"),
    "add_role": ("➕", "Add role", "Give a member a role"),
    "remove_role": ("➖", "Remove role", "Take a role from a member"),
    "timeout_member": ("⏳", "Timeout member", "Apply a Discord timeout"),
    "untimeout_member": ("⏱️", "Remove timeout", "Lift a member's timeout"),
    "kick_member": ("👢", "Kick member", "Kick a member from the server"),
    "ban_member": ("🔨", "Ban member", "Ban a member from the server"),
    "unban_member": ("🕊️", "Unban user", "Lift a server ban"),
    "jail_member": ("⛓️", "Jail member", "Use this server's jail role"),
    "unjail_member": ("🔓", "Unjail member", "Release a jailed member"),
}

MAX_ACTION_TARGET = 100
MAX_ACTION_REASON = 500
MAX_ROLE_TEXT = 100
MAX_NICKNAME = 32
MAX_DURATION_TEXT = 20
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 28 * 24 * 3600
MAX_JAIL_SECONDS = 365 * 24 * 3600
DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([smhdw])", re.I)

#: Names the builder refuses so a built command cannot shadow its own editor or
#: a core Discord action.
RESERVED_NAMES = {"buildcommand", "bc", "commandbuilder", "help"}

#: Add-menu entries: value -> (emoji, label, description).
ADD_OPTIONS: dict[str, tuple[str, str, str]] = {
    "message": ("💬", "Message", "Send plain text"),
    "embed": ("🖼️", "Embed", "Send a coloured embed"),
    "if_arg": ("🔀", "If a word matches", "Compare one of the command's words"),
    "if_contains": ("🔎", "If the message contains", "Look for text anywhere"),
    "if_role": ("🎭", "If the author has a role", "Match a role name or ID"),
    "if_var": ("📦", "If a variable matches", "Compare a stored variable"),
    "set": ("🔧", "Set a variable", "Store text for later blocks"),
    "request": ("🌐", "HTTP request", "Fetch a URL into a variable"),
    "json": ("🧩", "Extract from JSON", "Pull a value from a saved response"),
    **ACTION_BLOCKS,
    "jail_roulette": ("🎲", "Jail roulette", "React to enter; jail one random member"),
    "delay": ("⏳", "Wait", "Pause before the next block"),
}

#: How each condition reads in the editor.
CONDITION_HINTS: dict[str, str] = {
    "arg_equals": "arg 1 == hello",
    "arg_contains": "arg 1 contains hi",
    "message_contains": "message contains hello",
    "has_role": "role Admin",
    "var_equals": "var mode == live",
    "var_contains": "var mode contains live",
    "author_id": "author 123456789012345678",
    "channel_id": "channel 123456789012345678",
}


# ---------------------------------------------------------------------------
# Definitions and blocks
# ---------------------------------------------------------------------------


def definition_key(definition: Mapping[str, Any]) -> str:
    """The JSON key for *definition* (one command per name per scope)."""
    scope = definition.get("scope")
    name = definition["name"]
    if scope == "global":
        return f"global:::{name}"
    if scope == "user":
        return f"user:{int(definition.get('created_by') or 0)}:{name}"
    return f"guild:{int(definition.get('guild_id') or 0)}:{name}"


def new_definition(
    name: str,
    *,
    description: str = "",
    scope: str = "guild",
    guild_id: int | None = None,
    author_id: int = 0,
) -> dict:
    """A blank saved-command definition."""
    scope = scope if scope in SCOPES else "guild"
    now = time.time()
    return {
        "name": name.strip().lower(),
        "description": (description or "").strip(),
        "scope": scope,
        "guild_id": None if scope in ("user", "global") else guild_id,
        "created_by": int(author_id),
        "created_at": now,
        "updated_at": now,
        "required_permission": DEFAULT_PERMISSION,
        "blocks": [],
        "subcommands": {},
        "listener": {"enabled": False, "contains": "", "channel_id": None},
    }


def _block_problems(blocks: Any, problems: list[str], *, label: str, depth: int = 0) -> None:
    if not isinstance(blocks, list):
        problems.append(f"{label}: blocks must be a list")
        return
    if len(blocks) > MAX_BLOCKS:
        problems.append(f"{label}: at most {MAX_BLOCKS} blocks (found {len(blocks)})")
    for index, block in enumerate(blocks, 1):
        where = f"{label} block {index}"
        if not isinstance(block, dict):
            problems.append(f"{where}: not a block")
            continue
        kind = block.get("type")
        if kind == "message":
            text = block.get("text")
            if not isinstance(text, str) or not text.strip():
                problems.append(f"{where}: the message is empty")
            elif len(text) > MAX_TEXT:
                problems.append(f"{where}: messages are limited to {MAX_TEXT} characters")
        elif kind == "embed":
            title = str(block.get("title") or "")
            description = str(block.get("description") or "")
            footer = str(block.get("footer") or "")
            if not title.strip() and not description.strip():
                problems.append(f"{where}: an embed needs a title or description")
            if len(title) > 256:
                problems.append(f"{where}: embed titles are limited to 256 characters")
            if len(description) > MAX_EMBED_DESCRIPTION:
                problems.append(
                    f"{where}: embed descriptions are limited to {MAX_EMBED_DESCRIPTION} characters"
                )
            if len(footer) > 2_048:
                problems.append(f"{where}: embed footers are limited to 2048 characters")
            if block.get("color") and normalize_color(str(block["color"])) is None:
                problems.append(f"{where}: the colour must be a hex value such as 5865F2")
            fields = block.get("fields") or []
            if not isinstance(fields, list):
                problems.append(f"{where}: fields must be a list")
            else:
                if len(fields) > MAX_FIELDS:
                    problems.append(f"{where}: at most {MAX_FIELDS} embed fields")
                for field_index, field in enumerate(fields, 1):
                    if not isinstance(field, dict):
                        problems.append(f"{where} field {field_index}: not a field")
                        continue
                    if not str(field.get("name") or "").strip():
                        problems.append(f"{where} field {field_index}: needs a name")
                    elif len(str(field.get("name"))) > 256:
                        problems.append(
                            f"{where} field {field_index}: names are limited to 256 characters"
                        )
                    if not str(field.get("value") or "").strip():
                        problems.append(f"{where} field {field_index}: needs a value")
                    elif len(str(field.get("value"))) > 1_024:
                        problems.append(
                            f"{where} field {field_index}: values are limited to 1024 characters"
                        )
        elif kind == "if":
            if not valid_condition(block.get("condition")):
                problems.append(f"{where}: the condition is not one the builder understands")
            if depth >= MAX_DEPTH:
                problems.append(f"{where}: if blocks can only nest {MAX_DEPTH} deep")
            else:
                _block_problems(block.get("then") or [], problems, label=f"{where} → then", depth=depth + 1)
                _block_problems(block.get("else") or [], problems, label=f"{where} → else", depth=depth + 1)
        elif kind == "set":
            if not VAR_RE.match(str(block.get("name") or "")):
                problems.append(f"{where}: variable names use letters, numbers, _ and -")
            if len(str(block.get("value") or "")) > MAX_TEXT:
                problems.append(f"{where}: values are limited to {MAX_TEXT} characters")
        elif kind == "request":
            method = str(block.get("method") or "GET").upper()
            if method not in ("GET", "POST"):
                problems.append(f"{where}: only GET and POST requests are supported")
            url = str(block.get("url") or "")
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                problems.append(f"{where}: the URL must start with http:// or https://")
            elif len(url) > MAX_HTTP_URL:
                problems.append(f"{where}: URLs are limited to {MAX_HTTP_URL} characters")
            if len(str(block.get("body") or "")) > MAX_TEXT:
                problems.append(f"{where}: request bodies are limited to {MAX_TEXT} characters")
            if block.get("save") and not VAR_RE.match(str(block["save"])):
                problems.append(f"{where}: the result variable name is not valid")
        elif kind == "json":
            if not VAR_RE.match(str(block.get("source") or "")):
                problems.append(f"{where}: the source variable name is not valid")
            try:
                json_path_parts(str(block.get("path") or ""))
            except ValueError as exc:
                problems.append(f"{where}: {exc}")
            if not VAR_RE.match(str(block.get("save") or "")):
                problems.append(f"{where}: the variable to save into is not valid")
        elif kind in ACTION_BLOCKS:
            _action_problems(block, problems, where)
        elif kind == "jail_roulette":
            _roulette_problems(block, problems, where)
        elif kind == "delay":
            try:
                seconds = float(block.get("seconds", 0))
            except (TypeError, ValueError):
                problems.append(f"{where}: the wait must be a number of seconds")
            else:
                if not 0 <= seconds <= MAX_DELAY:
                    problems.append(f"{where}: waits are between 0 and {MAX_DELAY:g} seconds")
        else:
            problems.append(f"{where}: unknown block type {kind!r}")


def validate_definition(definition: Mapping[str, Any]) -> list[str]:
    """Everything wrong with *definition*, ready to show an admin."""
    problems: list[str] = []
    name = str(definition.get("name") or "")
    if not NAME_RE.match(name):
        problems.append("the command name must be 1-32 characters of a-z, 0-9, _ or -")
    if len(str(definition.get("description") or "")) > 100:
        problems.append("descriptions are limited to 100 characters")
    scope = definition.get("scope")
    if scope not in SCOPES:
        problems.append("the scope must be user, guild or global")
    elif scope == "guild" and not definition.get("guild_id"):
        problems.append("guild commands need a server")
    elif scope == "user" and not definition.get("created_by"):
        problems.append("personal commands need an author")
    permission = str(definition.get("required_permission") or DEFAULT_PERMISSION)
    if permission not in PERMISSIONS:
        problems.append("the run permission is not one the builder offers")
    _block_problems(definition.get("blocks") or [], problems, label="root")
    subcommands = definition.get("subcommands") or {}
    if not isinstance(subcommands, dict):
        problems.append("subcommands must be a mapping")
    else:
        if len(subcommands) > MAX_SUBCOMMANDS:
            problems.append(f"at most {MAX_SUBCOMMANDS} subcommands")
        for sub_name, sub in subcommands.items():
            if not NAME_RE.match(str(sub_name)):
                problems.append(f"subcommand {sub_name!r}: invalid name")
            if not isinstance(sub, dict):
                problems.append(f"subcommand {sub_name}: not a subcommand")
                continue
            if len(str(sub.get("description") or "")) > 100:
                problems.append(f"subcommand {sub_name}: description is limited to 100 characters")
            _block_problems(sub.get("blocks") or [], problems, label=f"subcommand {sub_name}")
    listener = definition.get("listener") or {}
    if not isinstance(listener, dict):
        problems.append("the listener must be a mapping")
    elif listener.get("enabled"):
        contains = str(listener.get("contains") or "").strip()
        if not contains:
            problems.append("the listener needs text to look for")
        if len(contains) > 100:
            problems.append("listener text is limited to 100 characters")
    if not (definition.get("blocks") or subcommands or (listener or {}).get("enabled")):
        problems.append("add at least one block, subcommand or listener")
    return problems


def normalize_color(value: str) -> str | None:
    """``#5865f2``/``5865F2`` -> ``5865F2``; ``None`` when it is not a colour."""
    cleaned = value.strip().lstrip("#")
    return cleaned.upper() if re.fullmatch(r"[0-9a-fA-F]{6}", cleaned) else None


def required_permission(definition: Mapping[str, Any]) -> str:
    """The permission value stored on *definition*, with a safe default."""
    value = str(definition.get("required_permission") or DEFAULT_PERMISSION)
    return value if value in PERMISSIONS else DEFAULT_PERMISSION


def permission_label(definition: Mapping[str, Any]) -> str:
    """The readable permission a command requires, such as ``Manage Messages``."""
    return PERMISSIONS[required_permission(definition)]


def has_required_permission(definition: Mapping[str, Any], member: Any) -> bool:
    """Whether *member* may run a guild or global command.

    ``everyone`` always passes. Administrator implies every other permission,
    and a missing guild member always fails.
    """
    permission = required_permission(definition)
    if permission == "everyone":
        return True
    permissions = getattr(member, "guild_permissions", None)
    if permissions is None:
        return False
    if getattr(permissions, "administrator", False):
        return True
    return bool(getattr(permissions, permission, False))


def parse_duration_seconds(value: str) -> int:
    """Turn ``30m``, ``2h30m`` or ``7d`` into seconds.

    A bare number is treated as seconds. Raises ``ValueError`` with a sentence
    the builder can show when the input is not a duration.
    """
    raw = str(value or "").strip().lower()
    if not raw:
        raise ValueError("Add a duration like 30m, 2h or 7d.")
    if raw.isdigit():
        return int(raw)
    total = 0.0
    position = 0
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    for match in DURATION_RE.finditer(raw):
        if raw[position : match.start()].strip():
            raise ValueError("Use a duration like 30m, 2h or 7d.")
        total += float(match.group(1)) * units[match.group(2).lower()]
        position = match.end()
    if position == 0 or raw[position:].strip() or total <= 0:
        raise ValueError("Use a duration like 30m, 2h or 7d.")
    return int(total)


def _action_problems(
    block: Mapping[str, Any], problems: list[str], where: str
) -> None:
    """Validation shared by the member-action blocks."""
    kind = str(block.get("type"))
    target = str(block.get("target") or "").strip()
    if not target:
        problems.append(f"{where}: choose who the action targets")
    elif len(target) > MAX_ACTION_TARGET:
        problems.append(f"{where}: targets are limited to {MAX_ACTION_TARGET} characters")
    reason = str(block.get("reason") or "")
    if len(reason) > MAX_ACTION_REASON:
        problems.append(f"{where}: reasons are limited to {MAX_ACTION_REASON} characters")
    if kind == "rename_member":
        if len(str(block.get("nickname") or "")) > MAX_NICKNAME:
            problems.append(f"{where}: nicknames are limited to {MAX_NICKNAME} characters")
    elif kind in ("add_role", "remove_role"):
        role = str(block.get("role") or "").strip()
        if not role:
            problems.append(f"{where}: choose a role name or ID")
        elif len(role) > MAX_ROLE_TEXT:
            problems.append(f"{where}: roles are limited to {MAX_ROLE_TEXT} characters")
    elif kind in ("timeout_member", "jail_member"):
        duration = str(block.get("duration") or "").strip()
        if kind == "timeout_member" and not duration:
            problems.append(f"{where}: add a timeout duration such as 10m")
        elif duration and "{" not in duration:
            try:
                seconds = parse_duration_seconds(duration)
            except ValueError as exc:
                problems.append(f"{where}: {exc}")
            else:
                if kind == "timeout_member" and not (
                    MIN_TIMEOUT_SECONDS <= seconds <= MAX_TIMEOUT_SECONDS
                ):
                    problems.append(f"{where}: timeouts are between 30 seconds and 28 days")
                elif kind == "jail_member" and not (
                    0 < seconds <= MAX_JAIL_SECONDS
                ):
                    problems.append(f"{where}: jail durations are between 1 second and 365 days")


def make_block(kind: str, values: Mapping[str, str]) -> dict:
    """Build a new block from the modal's values.

    Raises ``ValueError`` with a sentence an admin can act on when a field is
    unusable, so the editor can keep their input open instead of saving junk.
    """
    get = lambda key: str(values.get(key) or "").strip()  # noqa: E731
    if kind == "message":
        text = str(values.get("text") or "")
        if not text.strip():
            raise ValueError("The message can't be empty.")
        return {"type": "message", "text": text[:MAX_TEXT]}
    if kind == "embed":
        color = normalize_color(get("color") or "2B2D31")
        if color is None:
            raise ValueError("The colour needs to be a six-digit hex value such as 5865F2.")
        fields: list[dict] = []
        for line in str(values.get("fields") or "").splitlines():
            if not line.strip():
                continue
            name, separator, field_value = line.partition("|")
            if not separator or not name.strip() or not field_value.strip():
                raise ValueError('Each field must be written as "Name | Value", one per line.')
            fields.append({"name": name.strip()[:256], "value": field_value.strip()[:1024]})
        title = get("title")[:256]
        description = str(values.get("description") or "")[:MAX_EMBED_DESCRIPTION]
        if not title and not description:
            raise ValueError("An embed needs a title or a description.")
        return {
            "type": "embed",
            "title": title,
            "description": description,
            "color": color,
            "footer": get("footer")[:2048],
            "fields": fields[:MAX_FIELDS],
        }
    if kind in ("if_arg", "if_contains", "if_role", "if_var"):
        condition = _condition_from_fields(kind, values)
        return {"type": "if", "condition": condition, "then": [], "else": []}
    if kind == "set":
        name = get("name")
        if not VAR_RE.match(name):
            raise ValueError("Variable names use letters, numbers, _ and -.")
        return {"type": "set", "name": name, "value": str(values.get("value") or "")[:MAX_TEXT]}
    if kind == "request":
        method = get("method").upper() or "GET"
        if method not in ("GET", "POST"):
            raise ValueError("The method must be GET or POST.")
        url = get("url")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("The URL must start with http:// or https://.")
        save = get("save")
        if save and not VAR_RE.match(save):
            raise ValueError("The result variable name is not valid.")
        return {
            "type": "request",
            "method": method,
            "url": url[:MAX_HTTP_URL],
            "body": str(values.get("body") or "")[:MAX_TEXT],
            "save": save,
        }
    if kind == "json":
        source = get("source")
        if not VAR_RE.match(source):
            raise ValueError("The source variable name is not valid.")
        path = get("path")
        try:
            json_path_parts(path)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        save = get("save")
        if not VAR_RE.match(save):
            raise ValueError("The variable to save into is not valid.")
        return {"type": "json", "source": source, "path": path, "save": save}
    if kind in ACTION_BLOCKS:
        target = get("target")
        if not target:
            raise ValueError("Choose who the action targets.")
        if len(target) > MAX_ACTION_TARGET:
            raise ValueError(f"Targets are limited to {MAX_ACTION_TARGET} characters.")
        action: dict[str, Any] = {"type": kind, "target": target}
        reason = str(values.get("reason") or "").strip()
        if reason:
            action["reason"] = reason[:MAX_ACTION_REASON]
        if kind == "rename_member":
            action["nickname"] = str(values.get("nickname") or "").strip()[:MAX_NICKNAME]
        elif kind in ("add_role", "remove_role"):
            role = get("role")
            if not role:
                raise ValueError("Choose a role name or ID.")
            action["role"] = role[:MAX_ROLE_TEXT]
        elif kind in ("timeout_member", "jail_member"):
            duration = get("duration")
            if kind == "timeout_member" and not duration:
                raise ValueError("Add a timeout duration such as 10m.")
            if duration and "{" not in duration:
                seconds = parse_duration_seconds(duration)
                if kind == "timeout_member" and not (
                    MIN_TIMEOUT_SECONDS <= seconds <= MAX_TIMEOUT_SECONDS
                ):
                    raise ValueError("Timeouts are between 30 seconds and 28 days.")
                if kind == "jail_member" and not (0 < seconds <= MAX_JAIL_SECONDS):
                    raise ValueError("Jail durations are between 1 second and 365 days.")
            if duration:
                action["duration"] = duration[:MAX_DURATION_TEXT]
        return action
    if kind == "jail_roulette":
        title = get("title")[:256]
        description = str(values.get("description") or "")[:MAX_EMBED_DESCRIPTION]
        if not title and not description.strip():
            raise ValueError("The roulette embed needs a title or description.")
        color = normalize_color(get("color") or "2B2D31")
        if color is None:
            raise ValueError("The colour needs to be a six-digit hex value such as 5865F2.")
        emoji = get("emoji") or "🎲"
        if len(emoji) > 100:
            raise ValueError("Reaction emojis are limited to 100 characters.")
        try:
            seconds = int(get("seconds") or 20)
        except ValueError as exc:
            raise ValueError("The countdown must be a whole number of seconds.") from exc
        if not MIN_ROULETTE_SECONDS <= seconds <= MAX_ROULETTE_SECONDS:
            raise ValueError(
                f"Countdowns are between {MIN_ROULETTE_SECONDS} and "
                f"{MAX_ROULETTE_SECONDS} seconds."
            )
        return {
            "type": "jail_roulette",
            "title": title,
            "description": description,
            "color": color,
            "emoji": emoji,
            "seconds": seconds,
        }
    if kind == "delay":
        try:
            seconds = float(get("seconds") or 1)
        except ValueError as exc:
            raise ValueError("The wait must be a number of seconds.") from exc
        if not 0 <= seconds <= MAX_DELAY:
            raise ValueError(f"Waits are between 0 and {MAX_DELAY:g} seconds.")
        return {"type": "delay", "seconds": seconds}
    raise ValueError("That block type is not supported.")


def update_block(block: Mapping[str, Any], kind: str, values: Mapping[str, str]) -> dict:
    """Return *block* with new values, keeping an if block's branches."""
    if kind == "if_expr":
        condition = parse_condition(str(values.get("condition") or ""))
        if condition is None:
            raise ValueError(
                "That condition is not understood. Try one like "
                '"arg 1 == hello", "message contains hi", "role Admin", '
                '"var mode == live" or "author 123456789012345678".'
            )
        return {
            "type": "if",
            "condition": condition,
            "then": copy.deepcopy(block.get("then") or []),
            "else": copy.deepcopy(block.get("else") or []),
        }
    new_block = make_block(kind, values)
    if block.get("type") == "if" and new_block.get("type") == "if":
        new_block["then"] = copy.deepcopy(block.get("then") or [])
        new_block["else"] = copy.deepcopy(block.get("else") or [])
    return new_block


def _condition_from_fields(kind: str, values: Mapping[str, str]) -> dict:
    get = lambda key: str(values.get(key) or "").strip()  # noqa: E731
    if kind == "if_arg":
        try:
            index = int(get("index") or 1) - 1
        except ValueError as exc:
            raise ValueError("Which word is a number, starting at 1.") from exc
        if index < 0:
            raise ValueError("Which word is a number, starting at 1.")
        value = get("value")
        if not value:
            raise ValueError("Add the text to compare against.")
        return {"kind": "arg_equals", "index": index, "value": value[:200]}
    if kind == "if_contains":
        value = get("value")
        if not value:
            raise ValueError("Add the text to look for.")
        return {"kind": "message_contains", "value": value[:200]}
    if kind == "if_role":
        value = get("value")
        if not value:
            raise ValueError("Add a role name or ID.")
        return {"kind": "has_role", "value": value[:100]}
    name = get("name")
    if not VAR_RE.match(name):
        raise ValueError("Variable names use letters, numbers, _ and -.")
    value = get("value")
    if not value:
        raise ValueError("Add the text to compare against.")
    return {"kind": "var_equals", "name": name, "value": value[:200]}


def valid_condition(condition: Any) -> bool:
    if not isinstance(condition, dict):
        return False
    kind = condition.get("kind")
    if kind in ("arg_equals", "arg_contains"):
        try:
            index = int(condition.get("index", 0))
        except (TypeError, ValueError):
            return False
        return 0 <= index < 50 and isinstance(condition.get("value"), str)
    if kind in ("message_contains", "has_role"):
        return isinstance(condition.get("value"), str)
    if kind in ("var_equals", "var_contains"):
        return bool(VAR_RE.match(str(condition.get("name") or ""))) and isinstance(
            condition.get("value"), str
        )
    if kind in ("author_id", "channel_id"):
        try:
            int(condition.get("value"))
        except (TypeError, ValueError):
            return False
        return True
    return False


def condition_text(condition: Mapping[str, Any]) -> str:
    """A short human description of a condition."""
    kind = condition.get("kind")
    value = condition.get("value", "")
    if kind == "arg_equals":
        return f'word {int(condition.get("index", 0)) + 1} is "{value}"'
    if kind == "arg_contains":
        return f'word {int(condition.get("index", 0)) + 1} contains "{value}"'
    if kind == "message_contains":
        return f'message contains "{value}"'
    if kind == "has_role":
        return f'author has role "{value}"'
    if kind == "var_equals":
        return f'variable {condition.get("name")} is "{value}"'
    if kind == "var_contains":
        return f'variable {condition.get("name")} contains "{value}"'
    if kind == "author_id":
        return f"author is {value}"
    if kind == "channel_id":
        return f"channel is {value}"
    return "unknown condition"


def condition_expression(condition: Mapping[str, Any]) -> str:
    """The editable one-line form of a condition."""
    kind = condition.get("kind")
    index = int(condition.get("index", 0)) + 1
    value = condition.get("value", "")
    if kind == "arg_equals":
        return f"arg {index} == {value}"
    if kind == "arg_contains":
        return f"arg {index} contains {value}"
    if kind == "message_contains":
        return f"message contains {value}"
    if kind == "has_role":
        return f"role {value}"
    if kind == "var_equals":
        return f"var {condition.get('name')} == {value}"
    if kind == "var_contains":
        return f"var {condition.get('name')} contains {value}"
    if kind == "author_id":
        return f"author {value}"
    if kind == "channel_id":
        return f"channel {value}"
    return ""


def parse_condition(text: str) -> dict | None:
    """Parse :func:`condition_expression` input back into a condition."""
    text = text.strip()
    match = re.match(r"^arg\s+(\d+)\s+(==|contains)\s+(.+)$", text, re.I)
    if match:
        index = int(match.group(1)) - 1
        if index < 0:
            return None
        kind = "arg_equals" if match.group(2) == "==" else "arg_contains"
        return {"kind": kind, "index": index, "value": match.group(3).strip()}
    match = re.match(r"^var\s+([A-Za-z0-9_-]+)\s+(==|contains)\s+(.+)$", text, re.I)
    if match:
        kind = "var_equals" if match.group(2) == "==" else "var_contains"
        return {"kind": kind, "name": match.group(1), "value": match.group(3).strip()}
    match = re.match(r"^message\s+contains\s+(.+)$", text, re.I)
    if match:
        return {"kind": "message_contains", "value": match.group(1).strip()}
    match = re.match(r"^role\s+(.+)$", text, re.I)
    if match:
        return {"kind": "has_role", "value": match.group(1).strip()}
    match = re.match(r"^author\s+(\d+)$", text, re.I)
    if match:
        return {"kind": "author_id", "value": match.group(1)}
    match = re.match(r"^channel\s+(\d+)$", text, re.I)
    if match:
        return {"kind": "channel_id", "value": match.group(1)}
    return None


def json_path_parts(path: str) -> list[str | int]:
    """Split a JSON path into dictionary keys and list positions.

    Dot paths such as ``recenttracks.track.0.name`` and bracket forms such as
    ``$.recenttracks.track[0]["#text"]`` are both accepted. A leading ``$`` is
    optional; quoted bracket keys may contain dots or spaces.
    """
    raw = str(path or "").strip()
    if raw.startswith("$"):
        raw = raw[1:].lstrip(".")
    if not raw:
        raise ValueError("The JSON path can't be empty.")
    if len(raw) > MAX_JSON_PATH:
        raise ValueError(f"JSON paths are limited to {MAX_JSON_PATH} characters.")
    parts: list[str | int] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == ".":
            index += 1
            if index >= len(raw):
                raise ValueError("The JSON path can't end with a dot.")
            if raw[index] == ".":
                raise ValueError("The JSON path has an empty key.")
            continue
        if char == "[":
            end = index + 1
            quote = ""
            while end < len(raw):
                current = raw[end]
                if quote:
                    if current == "\\":
                        end += 2
                        continue
                    if current == quote:
                        quote = ""
                elif current in "\"'":
                    quote = current
                elif current == "]":
                    break
                end += 1
            if end >= len(raw) or raw[end] != "]":
                raise ValueError("The JSON path is missing a closing ].")
            token = raw[index + 1 : end].strip()
            if not token:
                raise ValueError("The JSON path has an empty [] pair.")
            if token[0] in "\"'":
                if len(token) < 2 or token[-1] != token[0]:
                    raise ValueError("The JSON path has an unclosed quoted key.")
                if token[0] == '"':
                    try:
                        key = json.loads(token)
                    except json.JSONDecodeError as exc:
                        raise ValueError(
                            "The JSON path has an invalid quoted key."
                        ) from exc
                else:
                    key = token[1:-1].replace("\\'", "'").replace("\\\\", "\\")
                parts.append(key)
            else:
                try:
                    parts.append(int(token))
                except ValueError as exc:
                    raise ValueError(
                        "Array positions in a JSON path must be numbers."
                    ) from exc
            index = end + 1
            continue
        if char == "]":
            raise ValueError("The JSON path has an unexpected ].")
        start = index
        while index < len(raw) and raw[index] not in ".[]":
            index += 1
        key = raw[start:index].strip()
        if not key:
            raise ValueError("The JSON path has an empty key.")
        parts.append(key)
    return parts


def json_extract(text: str, path: str) -> str:
    """The value at *path* in a JSON document, or ``""`` when absent.

    Strings are returned unchanged; numbers, booleans, lists and objects are
    JSON-encoded so a variable always holds readable text. A missing path, an
    invalid document and a JSON ``null`` all produce an empty value.
    """
    try:
        data = json.loads(str(text))
    except (TypeError, json.JSONDecodeError):
        return ""
    try:
        parts = json_path_parts(path)
    except ValueError:
        return ""
    current: Any = data
    for part in parts:
        if isinstance(current, dict):
            key = str(part)
            if key not in current:
                return ""
            current = current[key]
            continue
        if isinstance(current, list):
            if isinstance(part, str):
                try:
                    position = int(part)
                except ValueError:
                    return ""
            else:
                position = part
            try:
                current = current[position]
            except IndexError:
                return ""
            continue
        return ""
    if current is None:
        return ""
    if isinstance(current, str):
        return current[:MAX_TEXT]
    try:
        return json.dumps(current, ensure_ascii=False)[:MAX_TEXT]
    except (TypeError, ValueError):
        return ""


def _roulette_problems(
    block: Mapping[str, Any], problems: list[str], where: str
) -> None:
    title = str(block.get("title") or "")
    description = str(block.get("description") or "")
    if not title.strip() and not description.strip():
        problems.append(f"{where}: the roulette embed needs a title or description")
    if len(title) > 256:
        problems.append(f"{where}: embed titles are limited to 256 characters")
    if len(description) > MAX_EMBED_DESCRIPTION:
        problems.append(
            f"{where}: embed descriptions are limited to {MAX_EMBED_DESCRIPTION} characters"
        )
    if block.get("color") and normalize_color(str(block["color"])) is None:
        problems.append(f"{where}: the colour must be a hex value such as 5865F2")
    if not str(block.get("emoji") or "").strip():
        problems.append(f"{where}: add a reaction emoji")
    elif len(str(block["emoji"])) > 100:
        problems.append(f"{where}: reaction emojis are limited to 100 characters")
    try:
        seconds = int(block.get("seconds", 20))
    except (TypeError, ValueError):
        problems.append(f"{where}: the countdown must be a whole number of seconds")
    else:
        if not MIN_ROULETTE_SECONDS <= seconds <= MAX_ROULETTE_SECONDS:
            problems.append(
                f"{where}: countdowns are between {MIN_ROULETTE_SECONDS} and "
                f"{MAX_ROULETTE_SECONDS} seconds"
            )


def block_emoji(block: Mapping[str, Any]) -> str:
    kind = str(block.get("type"))
    if kind in ACTION_BLOCKS:
        return ACTION_BLOCKS[kind][0]
    return {
        "message": "💬",
        "embed": "🖼️",
        "if": "🔀",
        "set": "🔧",
        "request": "🌐",
        "json": "🧩",
        "jail_roulette": "🎲",
        "delay": "⏳",
    }.get(kind, "❓")


def summarize_block(block: Mapping[str, Any], *, short: bool = False) -> str:
    """A one-line description for the block list."""
    kind = block.get("type")
    if kind == "message":
        text = " ".join(str(block.get("text") or "").split())
        text = text[:70] + ("…" if len(text) > 70 else "")
        return f'"{text}"' if text else "(empty message)"
    if kind == "embed":
        title = str(block.get("title") or "").strip()
        description = " ".join(str(block.get("description") or "").split())
        label = title or description[:60] or "(empty embed)"
        if short:
            return label
        fields = len(block.get("fields") or [])
        return f'Embed "{label}"' + (f" · {fields} field(s)" if fields else "")
    if kind == "if":
        if short:
            return f"If {condition_text(block.get('condition') or {})}"
        then_count = len(block.get("then") or [])
        else_count = len(block.get("else") or [])
        return (
            f"If {condition_text(block.get('condition') or {})} "
            f"· then {then_count} · else {else_count}"
        )
    if kind == "set":
        value = " ".join(str(block.get("value") or "").split())
        value = value[:50] + ("…" if len(value) > 50 else "")
        return f"Set {block.get('name')} = \"{value}\""
    if kind == "request":
        return (
            f'{str(block.get("method") or "GET").upper()} {block.get("url")}'
            + (f' → {block.get("save")}' if block.get("save") else "")
        )
    if kind == "json":
        source = str(block.get("source") or "response")
        path = str(block.get("path") or "")
        if len(path) > 42:
            path = path[:41] + "…"
        label = path if source == "response" else f"{source}:{path}"
        text = f"JSON {label} → {block.get('save')}"
        return text[:90] + ("…" if len(text) > 90 else "")
    if kind in ACTION_BLOCKS:
        target = str(block.get("target") or "target")
        text = f"{ACTION_BLOCKS[kind][1]} {target}"
        if kind in ("add_role", "remove_role"):
            text += f" · {block.get('role')}"
        elif kind in ("timeout_member", "jail_member") and block.get("duration"):
            text += f" · {block.get('duration')}"
        elif kind == "rename_member" and block.get("nickname"):
            text += f" → {block.get('nickname')}"
        return text[:90] + ("…" if len(text) > 90 else "")
    if kind == "jail_roulette":
        return (
            f"Jail roulette · {block.get('emoji') or '🎲'} · "
            f"{block.get('seconds') or 20}s"
        )
    if kind == "delay":
        return f'Wait {float(block.get("seconds") or 0):g}s'
    return str(kind)


# ---------------------------------------------------------------------------
# Placeholders
# ---------------------------------------------------------------------------


def interpolate(
    text: str,
    ctx: commands.Context,
    variables: Mapping[str, str],
    args: list[str] | None = None,
) -> str:
    """Fill the builder's placeholders; unknown braces are left alone.

    Braces matter to JSON and to people typing examples, so a token is only
    replaced when it names something the runner knows about.
    """
    args = args or []

    def value_for(token: str) -> str | None:
        lower = token.lower()
        guild = ctx.guild
        if lower in ("author", "author.name", "author.display"):
            return getattr(ctx.author, "display_name", ctx.author.name)
        if lower == "author.id":
            return str(ctx.author.id)
        if lower == "author.mention":
            return ctx.author.mention
        if lower in ("guild", "guild.name"):
            return guild.name if guild else ""
        if lower == "guild.id":
            return str(guild.id) if guild else ""
        if lower in ("channel", "channel.name"):
            return getattr(ctx.channel, "name", "")
        if lower == "channel.id":
            return str(ctx.channel.id)
        if lower == "channel.mention":
            return getattr(ctx.channel, "mention", "")
        if lower == "args":
            return " ".join(args)
        if lower.startswith("arg") and lower[3:].isdigit():
            index = int(lower[3:])
            return args[index] if 0 <= index < len(args) else ""
        if lower == "prefix":
            return ctx.prefix or ""
        if lower == "now":
            return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if lower == "date":
            return datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if token.startswith("var:"):
            return str(variables.get(token[4:], ""))
        if lower.startswith("var:"):
            name = token[4:]
            return str(variables.get(name, ""))
        if token in variables:
            return str(variables[token])
        return None

    def replace(match: re.Match[str]) -> str:
        value = value_for(match.group(1))
        return match.group(0) if value is None else value

    return TOKEN_RE.sub(replace, text)


# ---------------------------------------------------------------------------
# Conditions and execution
# ---------------------------------------------------------------------------


def _role_matches(member: discord.abc.User, value: str) -> bool:
    roles = getattr(member, "roles", None)
    if not roles:
        return False
    value = value.strip().lower()
    for role in roles:
        if str(role.id) == value or role.name.lower() == value:
            return True
    return False


def condition_matches(
    condition: Mapping[str, Any],
    ctx: commands.Context,
    variables: Mapping[str, str],
    args: list[str],
) -> bool:
    kind = condition.get("kind")
    raw = str(condition.get("value") or "")
    expected = interpolate(raw, ctx, variables, args)
    if kind in ("arg_equals", "arg_contains"):
        index = int(condition.get("index", 0))
        if not 0 <= index < len(args):
            return False
        if kind == "arg_equals":
            return args[index].lower() == expected.lower()
        return expected.lower() in args[index].lower()
    if kind == "message_contains":
        return expected.lower() in str(getattr(ctx.message, "content", "")).lower()
    if kind == "has_role":
        return _role_matches(ctx.author, expected)
    if kind in ("var_equals", "var_contains"):
        actual = str(variables.get(str(condition.get("name")), ""))
        if kind == "var_equals":
            return actual.lower() == expected.lower()
        return expected.lower() in actual.lower()
    if kind == "author_id":
        return str(ctx.author.id) == expected
    if kind == "channel_id":
        return str(ctx.channel.id) == expected
    return False


def _to_color(value: Any) -> discord.Colour:
    if isinstance(value, int):
        return discord.Colour(value)
    normalized = normalize_color(str(value or "2B2D31"))
    return discord.Colour(int(normalized or "2B2D31", 16))


def _embed_from_block(block: Mapping[str, Any], ctx: commands.Context, variables, args) -> discord.Embed:
    title = interpolate(str(block.get("title") or ""), ctx, variables, args)
    description = interpolate(str(block.get("description") or ""), ctx, variables, args)
    embed = discord.Embed(
        title=title[:256] or None,
        description=description[:MAX_EMBED_DESCRIPTION] or None,
        colour=_to_color(block.get("color")),
    )
    footer = interpolate(str(block.get("footer") or ""), ctx, variables, args)
    if footer:
        embed.set_footer(text=footer[:2048])
    for field in block.get("fields") or []:
        name = interpolate(str(field.get("name") or ""), ctx, variables, args)
        value = interpolate(str(field.get("value") or ""), ctx, variables, args)
        if name and value:
            embed.add_field(name=name[:256], value=value[:1024], inline=False)
    return embed


async def _resolve_public_host(url: str) -> None:
    """Refuse requests aimed back at the host or its private network."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("the URL must start with http:// or https://")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("that URL has an invalid port") from exc
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            parsed.hostname,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ValueError("the host could not be resolved") from exc
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise ValueError("the host resolved to an unusable address") from None
        if not ip.is_global:
            raise ValueError("requests to private or local addresses are blocked")


async def http_fetch(method: str, url: str, body: str = "") -> str:
    """Fetch *url* and return a short result string for a variable.

    Failures come back as text rather than raising, because a built command
    should be able to show the problem with ``{var:name}`` instead of dying.
    Redirects are not followed and private addresses are refused.
    """
    try:
        await _resolve_public_host(url)
    except ValueError as exc:
        return f"request blocked: {exc}"
    method = method.upper()
    if method not in ("GET", "POST"):
        return "request blocked: only GET and POST are supported"
    headers = {"User-Agent": "SlimeyBot-CommandBuilder/1.0"}
    payload: str | None = None
    if method == "POST" and body:
        payload = body
        if body.lstrip().startswith(("{", "[")):
            headers["Content-Type"] = "application/json"
        else:
            headers["Content-Type"] = "text/plain; charset=utf-8"
    try:
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method,
                url,
                data=payload,
                headers=headers,
                allow_redirects=False,
            ) as response:
                raw = await response.content.read(MAX_HTTP_BYTES + 1)
                text = raw.decode(response.charset or "utf-8", "replace")
                if len(text) > MAX_HTTP_BYTES:
                    text = text[:MAX_HTTP_BYTES] + "…"
                if not 200 <= response.status < 300:
                    return f"HTTP {response.status} {response.reason}: {text[:1_500]}"
                return text
    except asyncio.TimeoutError:
        return f"request failed: timed out after {HTTP_TIMEOUT}s"
    except aiohttp.ClientError as exc:
        return f"request failed: {exc.__class__.__name__}"
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("command builder request failed", exc_info=True)
        return f"request failed: {exc.__class__.__name__}"


class Runner:
    """Execute a block list against one invocation."""

    def __init__(self, ctx: commands.Context, *, args: list[str] | None = None) -> None:
        self.ctx = ctx
        self.args = list(args or [])
        self.variables: dict[str, str] = {}
        self.executed = 0
        self.deadline = asyncio.get_running_loop().time() + RUN_DEADLINE

    async def run(self, blocks: list[dict], *, depth: int = 0) -> None:
        if depth > MAX_DEPTH:
            return
        for block in blocks:
            if asyncio.get_running_loop().time() > self.deadline:
                raise RuntimeError("that command took too long to finish")
            self.executed += 1
            if self.executed > MAX_EXECUTED:
                return
            await self._execute(block, depth)

    async def _send(self, content: str | None = None, *, embed: discord.Embed | None = None) -> None:
        if content is not None:
            content = content[:MAX_TEXT]
            if not content.strip():
                return
        await self.ctx.send(content=content, embed=embed)

    def _interpolate(self, value: Any) -> str:
        return interpolate(str(value or ""), self.ctx, self.variables, self.args)

    def _member_problem(
        self, member: discord.Member, *, allow_self: bool = False
    ) -> str | None:
        """Why this command cannot safely act on *member*, if it cannot."""
        guild = self.ctx.guild
        if guild is None:
            return "That action needs a server."
        me = guild.me
        if me is None:
            return "I can't see my own server member."
        if member.id == me.id:
            return "I can't target myself."
        if member.id == guild.owner_id:
            return "I can't target the server owner."
        actor = self.ctx.author
        if member.id == actor.id:
            if not allow_self:
                return "You can't target yourself with that action."
        elif isinstance(actor, discord.Member) and actor.id != guild.owner_id:
            if actor.top_role <= member.top_role:
                return "You can't target someone with an equal or higher role."
        if member.top_role >= me.top_role:
            return "My role isn't above that member's highest role."
        return None

    def _bot_permission_problem(self, permission: str, label: str) -> str | None:
        guild = self.ctx.guild
        me = getattr(guild, "me", None)
        permissions = getattr(me, "guild_permissions", None)
        if permissions is not None and not getattr(permissions, permission, False):
            return f"I need the **{label}** permission to do that."
        return None

    async def _resolve_target_member(
        self, value: str
    ) -> discord.Member | None:
        guild = self.ctx.guild
        if guild is None:
            return None
        text = (value or "").strip()
        if not text:
            return None
        if text.lower() in ("author", "me", "self"):
            return self.ctx.author if isinstance(self.ctx.author, discord.Member) else None
        mention = re.fullmatch(r"<@!?(\d+)>", text)
        if mention or text.isdigit():
            user_id = int(mention.group(1) if mention else text)
            member = guild.get_member(user_id)
            if member is not None:
                return member
            try:
                return await guild.fetch_member(user_id)
            except (discord.NotFound, discord.HTTPException):
                return None
        lowered = text.lower().lstrip("@")
        members = list(guild.members)
        exact = [
            member
            for member in members
            if lowered
            in (
                member.name.lower(),
                member.display_name.lower(),
                str(member).lower(),
            )
        ]
        if len(exact) == 1:
            return exact[0]
        partial = [
            member
            for member in members
            if lowered in member.name.lower()
            or lowered in member.display_name.lower()
        ]
        return partial[0] if len(partial) == 1 else None

    async def _resolve_target_user(self, value: str) -> Any:
        member = await self._resolve_target_member(value)
        if member is not None:
            return member
        text = (value or "").strip()
        mention = re.fullmatch(r"<@!?(\d+)>", text)
        if not mention and not text.isdigit():
            return None
        user_id = int(mention.group(1) if mention else text)
        bot = getattr(self.ctx, "bot", None)
        if bot is None:
            return None
        try:
            return await bot.fetch_user(user_id)
        except (discord.NotFound, discord.HTTPException):
            return None

    def _resolve_target_role(self, value: str) -> discord.Role | None:
        guild = self.ctx.guild
        if guild is None:
            return None
        text = (value or "").strip().lstrip("@")
        mention = re.fullmatch(r"<@&(\d+)>", text)
        if mention or text.isdigit():
            role_id = int(mention.group(1) if mention else text)
            return guild.get_role(role_id)
        lowered = text.lower()
        exact = [role for role in guild.roles if role.name.lower() == lowered]
        if len(exact) == 1:
            return exact[0]
        partial = [role for role in guild.roles if lowered in role.name.lower()]
        return partial[0] if len(partial) == 1 else None

    async def _action_member(
        self, kind: str, block: Mapping[str, Any]
    ) -> discord.Member | None:
        target = self._interpolate(block.get("target")).strip()
        member = await self._resolve_target_member(target)
        if member is None:
            await self._send(
                f"⚠️ I couldn't find **{target or 'that member'}** in this server."
            )
            return None
        allow_self = kind in ("rename_member", "add_role", "remove_role")
        problem = self._member_problem(member, allow_self=allow_self)
        if problem:
            await self._send(f"⚠️ {problem}")
            return None
        return member

    async def _run_action(self, kind: str, block: Mapping[str, Any]) -> None:
        try:
            await self._dispatch_action(kind, block)
        except ValueError as error:
            await self._send(f"⚠️ {error}")
        except discord.Forbidden:
            await self._send("⚠️ I don't have permission to do that.")
        except discord.HTTPException:
            await self._send("⚠️ Discord refused that action.")

    async def _dispatch_action(
        self, kind: str, block: Mapping[str, Any]
    ) -> None:
        reason = self._interpolate(block.get("reason")).strip()[:MAX_ACTION_REASON]
        reason = reason or "No reason provided"
        if kind == "unban_member":
            target = self._interpolate(block.get("target")).strip()
            user = await self._resolve_target_user(target)
            if user is None:
                await self._send(f"⚠️ I couldn't find **{target or 'that user'}**.")
                return
            problem = self._bot_permission_problem("ban_members", "Ban Members")
            if problem:
                await self._send(f"⚠️ {problem}")
                return
            await self.ctx.guild.unban(user, reason=reason)
            await self._send(f"✅ Unbanned **{user}**.")
            return

        member = await self._action_member(kind, block)
        if member is None:
            return

        if kind == "rename_member":
            problem = self._bot_permission_problem(
                "manage_nicknames", "Manage Nicknames"
            )
            if problem:
                await self._send(f"⚠️ {problem}")
                return
            nickname = self._interpolate(block.get("nickname")).strip()[:MAX_NICKNAME]
            await member.edit(nick=nickname or None, reason=reason)
            await self._send(
                f"✅ Renamed {member.mention} "
                + (f"to **{nickname}**." if nickname else "back to their username.")
            )
        elif kind in ("add_role", "remove_role"):
            problem = self._bot_permission_problem("manage_roles", "Manage Roles")
            if problem:
                await self._send(f"⚠️ {problem}")
                return
            role_text = self._interpolate(block.get("role")).strip()
            role = self._resolve_target_role(role_text)
            if role is None:
                await self._send(f"⚠️ I couldn't find the role **{role_text}**.")
                return
            if role.is_default() or role.managed:
                await self._send("⚠️ I can't assign that role.")
                return
            me = self.ctx.guild.me
            if me is not None and role.position >= me.top_role.position:
                await self._send("⚠️ My role isn't above that role.")
                return
            if kind == "add_role":
                await member.add_roles(role, reason=reason)
                await self._send(f"✅ Gave {role.mention} to {member.mention}.")
            else:
                await member.remove_roles(role, reason=reason)
                await self._send(f"✅ Removed {role.mention} from {member.mention}.")
        elif kind == "timeout_member":
            problem = self._bot_permission_problem(
                "moderate_members", "Timeout Members"
            )
            if problem:
                await self._send(f"⚠️ {problem}")
                return
            duration = self._interpolate(block.get("duration")).strip()
            seconds = parse_duration_seconds(duration)
            if not MIN_TIMEOUT_SECONDS <= seconds <= MAX_TIMEOUT_SECONDS:
                raise ValueError("Timeouts are between 30 seconds and 28 days.")
            until = discord.utils.utcnow() + timedelta(seconds=seconds)
            await member.timeout(until, reason=reason)
            await self._send(f"✅ Timed out {member.mention} for **{duration}**.")
        elif kind == "untimeout_member":
            problem = self._bot_permission_problem(
                "moderate_members", "Timeout Members"
            )
            if problem:
                await self._send(f"⚠️ {problem}")
                return
            await member.timeout(None, reason=reason)
            await self._send(f"✅ Removed the timeout from {member.mention}.")
        elif kind == "kick_member":
            problem = self._bot_permission_problem("kick_members", "Kick Members")
            if problem:
                await self._send(f"⚠️ {problem}")
                return
            await member.kick(reason=reason)
            await self._send(f"✅ Kicked {member.mention}.")
        elif kind == "ban_member":
            problem = self._bot_permission_problem("ban_members", "Ban Members")
            if problem:
                await self._send(f"⚠️ {problem}")
                return
            await self.ctx.guild.ban(
                member, reason=reason, delete_message_seconds=0
            )
            await self._send(f"✅ Banned {member.mention}.")
        elif kind == "jail_member":
            moderation = getattr(self.ctx.bot, "get_cog", lambda _: None)("Moderation")
            if moderation is None or not hasattr(moderation, "jail_member"):
                await self._send("⚠️ The Moderation cog isn't loaded, so I can't jail.")
                return
            duration = self._interpolate(block.get("duration")).strip()
            seconds = parse_duration_seconds(duration) if duration else None
            ok, message = await moderation.jail_member(
                self.ctx.guild,
                member,
                moderator=self.ctx.author,
                reason=reason,
                duration_seconds=seconds,
            )
            await self._send(("✅ " if ok else "⚠️ ") + str(message))
        elif kind == "unjail_member":
            moderation = getattr(self.ctx.bot, "get_cog", lambda _: None)("Moderation")
            if moderation is None or not hasattr(moderation, "_release_target"):
                await self._send("⚠️ The Moderation cog isn't loaded, so I can't unjail.")
                return
            await moderation._release_target(
                self.ctx,
                str(member.id),
                label="released from jail",
                inactive="**{name}** is not currently jailed.",
                log_reason="Released from jail",
                log_author="Automatic Unjail",
            )

    async def _run_jail_roulette(self, block: Mapping[str, Any]) -> None:
        guild = self.ctx.guild
        if guild is None:
            await self._send("⚠️ The jail roulette needs a server.")
            return
        seconds = int(block.get("seconds") or 20)
        emoji = self._interpolate(block.get("emoji")).strip() or "🎲"
        self.variables.setdefault("winner", "nobody")
        self.variables.setdefault("winner_name", "nobody")
        self.variables.setdefault("tried", "—")
        self.variables.setdefault("count", "0")
        self.variables.setdefault("reactors", "0")
        self.variables["countdown"] = str(seconds)

        counter_block = dict(block)
        description = str(block.get("description") or "")
        title = str(block.get("title") or "")
        if "{countdown}" not in description and "{countdown}" not in title:
            counter_block["description"] = (
                description + "\n\n⏳ **{countdown}s remaining**"
            )[:MAX_EMBED_DESCRIPTION]
        try:
            message = await self.ctx.send(
                embed=_embed_from_block(
                    counter_block, self.ctx, self.variables, self.args
                )
            )
        except discord.HTTPException:
            await self._send("⚠️ I couldn't post the roulette message.")
            return
        if message is None:
            await self._send("⚠️ I couldn't post the roulette message.")
            return
        try:
            await message.add_reaction(emoji)
        except (discord.HTTPException, ValueError):
            await self._send("⚠️ I couldn't add that reaction.")
            return

        for remaining in range(seconds - 1, -1, -1):
            await asyncio.sleep(1)
            self.variables["countdown"] = str(remaining)
            try:
                await message.edit(
                    embed=_embed_from_block(
                        counter_block, self.ctx, self.variables, self.args
                    )
                )
            except discord.HTTPException:
                pass
        self.variables["countdown"] = "0"
        try:
            message = await message.fetch()
        except discord.HTTPException:
            pass

        reaction = next(
            (item for item in getattr(message, "reactions", []) if str(item.emoji) == emoji),
            None,
        )
        candidates: list[discord.Member] = []
        if reaction is not None:
            try:
                users = [user async for user in reaction.users()]
            except discord.HTTPException:
                users = []
            seen: set[int] = set()
            for user in users:
                if user.bot or user.id in seen:
                    continue
                member = guild.get_member(user.id)
                if member is not None:
                    candidates.append(member)
                    seen.add(user.id)
        random.shuffle(candidates)
        candidates = candidates[:50]

        moderation = getattr(self.ctx.bot, "get_cog", lambda _: None)("Moderation")
        winner: discord.Member | None = None
        attempted: list[str] = []
        if moderation is None or not hasattr(moderation, "jail_member"):
            attempted.append("The Moderation cog isn't loaded.")
        else:
            for member in candidates:
                problem = self._member_problem(member, allow_self=True)
                if problem:
                    attempted.append(f"{member.mention} — {problem}")
                    continue
                ok, result = await moderation.jail_member(
                    guild,
                    member,
                    moderator=self.ctx.author,
                    reason="Jail roulette",
                    duration_seconds=None,
                )
                if ok:
                    winner = member
                    break
                attempted.append(f"{member.mention} — {result}")

        self.variables["countdown"] = "0"
        self.variables["count"] = str(len(candidates))
        self.variables["reactors"] = str(len(candidates))
        self.variables["winner"] = winner.mention if winner else "nobody"
        self.variables["winner_name"] = winner.display_name if winner else "nobody"
        if attempted:
            self.variables["tried"] = "\n".join(attempted)[:3000]
        else:
            self.variables["tried"] = "No one reacted."
        self.variables["attempted"] = self.variables["tried"]

        result_block = dict(block)
        result_description = str(block.get("description") or "")
        if winner is not None:
            outcome = f"🎯 **Jailed:** {winner.mention}"
        elif candidates:
            outcome = "❌ **No one could be jailed.**"
        else:
            outcome = "❌ **No one reacted.**"
        extras: list[str] = []
        if "{winner}" not in result_description:
            extras.append(outcome)
        if "{tried}" not in result_description and candidates:
            extras.append(f"**Tried:**\n{self.variables['tried']}")
        if extras:
            result_block["description"] = (
                result_description + "\n\n" + "\n\n".join(extras)
            )[:MAX_EMBED_DESCRIPTION]
        try:
            await message.edit(
                embed=_embed_from_block(
                    result_block, self.ctx, self.variables, self.args
                )
            )
        except discord.HTTPException:
            await self._send(
                embed=_embed_from_block(
                    result_block, self.ctx, self.variables, self.args
                )
            )

    async def _execute(self, block: Mapping[str, Any], depth: int) -> None:
        kind = block.get("type")
        if kind == "message":
            text = interpolate(str(block.get("text") or ""), self.ctx, self.variables, self.args)
            await self._send(text)
        elif kind == "embed":
            await self._send(embed=_embed_from_block(block, self.ctx, self.variables, self.args))
        elif kind == "if":
            condition = block.get("condition") or {}
            branch = block.get("then") if condition_matches(
                condition, self.ctx, self.variables, self.args
            ) else block.get("else")
            await self.run(branch or [], depth=depth + 1)
        elif kind == "set":
            name = str(block.get("name") or "")
            value = interpolate(
                str(block.get("value") or ""), self.ctx, self.variables, self.args
            )
            if name:
                self.variables[name] = value[:MAX_TEXT]
        elif kind == "request":
            method = str(block.get("method") or "GET").upper()
            url = interpolate(str(block.get("url") or ""), self.ctx, self.variables, self.args)
            body = interpolate(str(block.get("body") or ""), self.ctx, self.variables, self.args)
            result = await http_fetch(method, url, body) if url else "request failed: no URL"
            save = str(block.get("save") or "")
            if save:
                self.variables[save] = result[:MAX_TEXT]
        elif kind == "json":
            source = str(block.get("source") or "")
            path = str(block.get("path") or "")
            save = str(block.get("save") or "")
            if source and path and save:
                self.variables[save] = json_extract(
                    self.variables.get(source, ""), path
                )
        elif kind in ACTION_BLOCKS:
            await self._run_action(kind, block)
        elif kind == "jail_roulette":
            await self._run_jail_roulette(block)
        elif kind == "delay":
            try:
                seconds = float(block.get("seconds") or 0)
            except (TypeError, ValueError):
                seconds = 0.0
            await asyncio.sleep(min(max(seconds, 0.0), MAX_DELAY))


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class CommandStore:
    """The saved definitions, loaded once and written atomically on change."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_PATH
        self._definitions: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self.loaded = False

    async def load(self) -> None:
        if self.loaded:
            return
        data = await asyncio.to_thread(self._read_sync)
        self._definitions = data
        self.loaded = True
        logger.info("Loaded %d builder command(s)", len(data))

    def _read_sync(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.exception("Could not read %s; starting with no builder commands", self.path)
            try:
                backup = self.path.with_suffix(f".corrupt-{int(time.time())}.json")
                os.replace(self.path, backup)
            except OSError:
                pass
            return {}
        definitions = raw.get("definitions") if isinstance(raw, dict) else None
        if not isinstance(definitions, dict):
            return {}
        clean: dict[str, dict] = {}
        for key, definition in definitions.items():
            if not isinstance(definition, dict) or not definition.get("name"):
                continue
            clean[str(key)] = definition
        return clean

    def _write_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "definitions": self._definitions},
            ensure_ascii=False,
            indent=2,
        )
        descriptor, temporary = tempfile.mkstemp(
            prefix="commandbuilder-", suffix=".json", dir=self.path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    async def upsert(self, definition: dict) -> None:
        await self.load()
        async with self._lock:
            self._definitions[definition_key(definition)] = copy.deepcopy(definition)
            await asyncio.to_thread(self._write_sync)

    async def remove(self, definition: Mapping[str, Any]) -> bool:
        return await self.remove_key(definition_key(definition))

    async def remove_key(self, key: str) -> bool:
        await self.load()
        async with self._lock:
            if key not in self._definitions:
                return False
            del self._definitions[key]
            await asyncio.to_thread(self._write_sync)
            return True

    def all(self) -> list[dict]:
        return [copy.deepcopy(definition) for definition in self._definitions.values()]

    def definitions_for(self, guild_id: int, user_id: int = 0) -> list[dict]:
        """*user_id*'s personal commands, then guild commands, then globals."""
        personal = (
            [
                copy.deepcopy(definition)
                for definition in self._definitions.values()
                if definition.get("scope") == "user"
                and int(definition.get("created_by") or 0) == int(user_id)
            ]
            if user_id
            else []
        )
        guild = [
            copy.deepcopy(definition)
            for definition in self._definitions.values()
            if definition.get("scope") == "guild"
            and int(definition.get("guild_id") or 0) == int(guild_id)
        ]
        global_ = [
            copy.deepcopy(definition)
            for definition in self._definitions.values()
            if definition.get("scope") == "global"
        ]
        personal.sort(key=lambda item: item["name"])
        guild.sort(key=lambda item: item["name"])
        global_.sort(key=lambda item: item["name"])
        return personal + guild + global_

    def find(self, guild_id: int, name: str, user_id: int = 0) -> dict | None:
        """A personal command wins, then a guild one, then a global one."""
        name = name.lower()
        if user_id:
            personal = self._definitions.get(f"user:{int(user_id)}:{name}")
            if personal is not None:
                return copy.deepcopy(personal)
        local = self._definitions.get(f"guild:{int(guild_id)}:{name}")
        if local is not None:
            return copy.deepcopy(local)
        global_ = self._definitions.get(f"global:::{name}")
        return copy.deepcopy(global_) if global_ is not None else None

    def key_exists(self, key: str) -> bool:
        return key in self._definitions

    def guild_count(self, guild_id: int) -> int:
        return sum(
            1
            for definition in self._definitions.values()
            if definition.get("scope") == "guild"
            and int(definition.get("guild_id") or 0) == int(guild_id)
        )

    def global_count(self) -> int:
        return sum(
            1
            for definition in self._definitions.values()
            if definition.get("scope") == "global"
        )

    def user_count(self, user_id: int) -> int:
        return sum(
            1
            for definition in self._definitions.values()
            if definition.get("scope") == "user"
            and int(definition.get("created_by") or 0) == int(user_id)
        )

    def global_owner(self, name: str) -> int | None:
        definition = self._definitions.get(f"global:::{name.lower()}")
        return int(definition.get("created_by") or 0) if definition else None

    def guild_names(self, guild_id: int) -> set[str]:
        return {
            definition["name"]
            for definition in self._definitions.values()
            if definition.get("scope") == "guild"
            and int(definition.get("guild_id") or 0) == int(guild_id)
        }
