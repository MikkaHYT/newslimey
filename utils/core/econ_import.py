"""Move one economy from a database file into a single server's own economy.

``!importecon <guild_id>`` attaches a bot database (a native ``tpnebot.db`` or
the older refbot economy schema) and copies its economy into the guild-scoped
economy for ``guild_id``. Guild-scoped rows are the ones the data layer keys
with ``scoped_user_hash(user_id, guild_id)``, and the scope's ``supply`` /
``charity_funds`` rows live at ``id = guild_id``, so an import can write the
whole guild economy without touching a single shared-economy row.

Everything is written in one transaction after the old scope rows are cleared,
so a failure part-way through leaves the guild's previous economy intact.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

from utils.core.economy_scope import use_scope
from utils.core.settings import GUILD_ECONOMY_KEY
from utils.security import hash_user_id, scoped_user_hash

logger = logging.getLogger("discord.client")

#: The ``:g<scope>`` marker scoped user hashes carry.
_SCOPE_SUFFIX = re.compile(r":g(\d+)$")

#: Table columns shared by the bot's own schema. Only the columns that exist in
#: the attached file are read, so an older export still imports.
_WALLET_COLS = (
    "user_id",
    "balance",
    "bank_balance",
    "wallet_frozen",
    "client_seed",
    "nonce",
    "server_seed",
    "previous_server_seed",
    "seed_rotated_at",
)
_ITEM_COLS = (
    "user_id",
    "name",
    "description",
    "quantity",
    "item_type",
    "category",
    "rarity",
    "effect",
    "effect_value",
    "effect_duration",
    "cooldown_seconds",
    "targetable",
    "daily_limit",
    "global_daily_limit",
    "tradable",
    "durability",
    "max_uses",
)
_EFFECT_COLS = (
    "user_id",
    "effect_type",
    "effect_value",
    "source_item_name",
    "expires_at",
    "created_at",
)
_COOLDOWN_COLS = ("user_id", "item_name", "cooldown_expiry")
_CRYPTO_COLS = ("user_id", "symbol", "amount", "purchase_price", "purchase_date")
_RAKEBACK_COLS = ("user_id", "accumulated", "last_claim", "total_claimed")
_LOAN_COLS = (
    "user_id",
    "principal",
    "interest_rate",
    "total_repay",
    "amount_paid",
    "defaulted_date",
    "due_date",
    "status",
)
_LOAN_PAYMENT_COLS = (
    "user_id",
    "payment_amount",
    "payment_date",
    "payment_method",
    "notes",
)
_JOB_COLS = (
    "user_id",
    "title",
    "base_salary",
    "days_employed",
    "streak",
    "last_worked",
    "hired_at",
)
_BOUNTY_COLS = (
    "target_id",
    "issuer_id",
    "claimer_id",
    "reward",
    "active",
    "created_at",
)
_TRANSACTION_COLS = (
    "from_user_id",
    "to_user_id",
    "amount",
    "description",
    "timestamp",
)
_SUPPLY_COLS = ("total_supply", "circulating", "treasury")
_CHARITY_COLS = (
    "balance",
    "enabled",
    "claim_threshold",
    "min_claim",
    "max_claim",
    "cooldown_seconds",
    "total_donated",
    "total_claimed",
)

class EconImportError(ValueError):
    """The attached file can't be used as an economy export."""


@dataclass
class VaultPreview:
    """What ``inspect_vault`` found in an attached vault data file."""

    source_scope: int
    users: int
    cards: int
    has_market: bool


@dataclass
class ExportPreview:
    """What ``inspect_export`` found, for the confirmation card."""

    format: str
    source_scope: int
    counts: dict[str, int] = field(default_factory=dict)
    wallet_total: Decimal = Decimal("0")
    bank_total: Decimal = Decimal("0")
    charity_balance: Decimal = Decimal("0")
    treasury: Decimal | None = None


# ---------------------------------------------------------------------------
# Reading the attached file
# ---------------------------------------------------------------------------
def _connect(path: str) -> sqlite3.Connection:
    """Open the attached database read-only."""
    try:
        con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise EconImportError(f"Could not open that file as SQLite: {exc}") from exc
    con.row_factory = sqlite3.Row
    return con


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}


def _select_columns(con: sqlite3.Connection, table: str, wanted: tuple[str, ...]) -> str:
    """The subset of ``wanted`` that exists in ``table``, as a select list."""
    present = _columns(con, table)
    return ", ".join(column for column in wanted if column in present)


def _scope_where(column: str, scope: int) -> tuple[str, dict[str, str]]:
    """SQL matching the rows belonging to one economy scope."""
    if scope:
        return f"{column} LIKE :scope_marker", {"scope_marker": f"%:g{int(scope)}"}
    return (
        f"({column} IS NULL OR {column} NOT LIKE '%:g%')",
        {},
    )


def _detect_scope(con: sqlite3.Connection) -> int:
    """Which economy in the file to import.

    The shared economy (scope ``0``) is the usual answer. If the file holds no
    unscoped wallets, the guild economy with the most wallets is used instead,
    so an export of one server's economy still imports.
    """
    if not _table_exists(con, "wallets"):
        return 0
    counts: dict[int, int] = {}
    for (user_id,) in con.execute("SELECT user_id FROM wallets"):
        match = _SCOPE_SUFFIX.search(str(user_id))
        scope = int(match.group(1)) if match else 0
        counts[scope] = counts.get(scope, 0) + 1
    if not counts:
        return 0
    # Prefer the shared economy whenever it has anything in it.
    if counts.get(0):
        return 0
    return max(counts, key=lambda key: counts[key])


def _make_resolver(
    con: sqlite3.Connection, source_scope: int = 0
) -> Callable[[Any], int | None]:
    """Map a stored user key back to a raw Discord ID.

    Handles raw numeric IDs (the older refbot schema), plain and scoped hashes
    through the attached file's identity tables, and the treasury/charity
    sentinels.
    """
    mapping: dict[str, int] = {}
    for table in ("user_identities", "economy_identities"):
        if not _table_exists(con, table):
            continue
        for user_hash, user_id in con.execute(f"SELECT user_hash, user_id FROM {table}"):
            mapping[str(user_hash)] = int(user_id)

    sentinels = {hash_user_id(0): 0, hash_user_id(-1): -1}
    if source_scope:
        # A guild-scoped source files its treasury and charity under scoped keys.
        sentinels[scoped_user_hash(0, source_scope)] = 0
        sentinels[scoped_user_hash(-1, source_scope)] = -1

    def resolve(value: Any) -> int | None:
        if value is None:
            return None
        key = str(value).strip()
        if not key:
            return None
        if key.lstrip("-").isdigit():
            return int(key)
        if key in mapping:
            return mapping[key]
        base = _SCOPE_SUFFIX.sub("", key)
        if base in sentinels:
            return sentinels[base]
        return mapping.get(base)

    return resolve


def _num(value: Any) -> float | None:
    """Convert a money/value cell to a float SQLite can bind."""
    if value is None:
        return None
    try:
        return float(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _rows(
    con: sqlite3.Connection, table: str, scope: int, *, column: str = "user_id"
) -> list[dict[str, Any]]:
    """All rows of ``table`` belonging to ``scope``, as dicts."""
    where, params = _scope_where(column, scope)
    return [
        dict(row)
        for row in con.execute(f"SELECT * FROM {table} WHERE {where}", params)
    ]


def _scoped_party_rows(
    con: sqlite3.Connection, table: str, scope: int, columns: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Rows of a two-party ledger table that belong to ``scope``."""
    first, second = columns[0], columns[1]
    if scope:
        where = f"{first} LIKE :scope_marker OR {second} LIKE :scope_marker"
        params = {"scope_marker": f"%:g{int(scope)}"}
    else:
        where = (
            f"({first} IS NULL OR {first} NOT LIKE '%:g%') "
            f"AND ({second} IS NULL OR {second} NOT LIKE '%:g%')"
        )
        params = {}
    return [dict(row) for row in con.execute(f"SELECT * FROM {table} WHERE {where}", params)]


def _single_scope_row(
    con: sqlite3.Connection, table: str, scope: int, columns: tuple[str, ...]
) -> dict[str, Any] | None:
    """The one row of a per-scope table (``id`` is the scope)."""
    if not _table_exists(con, table):
        return None
    selected = _select_columns(con, table, columns)
    if not selected:
        return None
    row = con.execute(
        f"SELECT {selected} FROM {table} WHERE id = ?", (int(scope) or 1,)
    ).fetchone()
    return dict(row) if row else None


def inspect_export(path: str, source_scope: int | None = None) -> ExportPreview:
    """Read just enough of the attached file for a confirmation card."""
    con = _connect(path)
    try:
        native = _table_exists(con, "wallets")
        legacy = _table_exists(con, "economy_accounts")
        if not native and not legacy:
            raise EconImportError(
                "That file doesn't contain a recognised economy. Supported "
                "formats are this bot's `wallets` schema and the older refbot "
                "`economy_accounts` schema."
            )

        scope = int(source_scope) if source_scope is not None else _detect_scope(con)
        counts: dict[str, int] = {}
        wallet_total = Decimal("0")
        bank_total = Decimal("0")
        charity_balance = Decimal("0")
        treasury: Decimal | None = None

        if native:
            where, params = _scope_where("user_id", scope)
            counts["wallets"] = con.execute(
                f"SELECT COUNT(*) FROM wallets WHERE {where}", params
            ).fetchone()[0]
            totals = con.execute(
                f"SELECT COALESCE(SUM(balance), 0), COALESCE(SUM(bank_balance), 0) "
                f"FROM wallets WHERE {where}",
                params,
            ).fetchone()
            wallet_total = Decimal(str(totals[0] or 0))
            bank_total = Decimal(str(totals[1] or 0))

            for table in ("items", "active_effects", "crypto_assets", "loans", "jobs"):
                if _table_exists(con, table):
                    counts[table] = con.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE {where}", params
                    ).fetchone()[0]
            first, second = "from_user_id", "to_user_id"
            rows_where = (
                f"{first} LIKE :scope_marker OR {second} LIKE :scope_marker"
                if scope
                else f"({first} IS NULL OR {first} NOT LIKE '%:g%') "
                f"AND ({second} IS NULL OR {second} NOT LIKE '%:g%')"
            )
            if _table_exists(con, "transactions"):
                counts["transactions"] = con.execute(
                    f"SELECT COUNT(*) FROM transactions WHERE {rows_where}",
                    {"scope_marker": f"%:g{scope}"} if scope else {},
                ).fetchone()[0]

            supply = _single_scope_row(con, "supply", scope, _SUPPLY_COLS)
            if supply:
                treasury = Decimal(str(supply.get("treasury") or 0))
            charity = _single_scope_row(con, "charity_funds", scope, _CHARITY_COLS)
            if charity:
                charity_balance = Decimal(str(charity.get("balance") or 0))
        else:
            counts["wallets"] = con.execute(
                "SELECT COUNT(*) FROM economy_accounts"
            ).fetchone()[0]
            totals = con.execute(
                "SELECT COALESCE(SUM(wallet), 0), COALESCE(SUM(bank), 0) "
                "FROM economy_accounts"
            ).fetchone()
            wallet_total = Decimal(str(totals[0] or 0))
            bank_total = Decimal(str(totals[1] or 0))
            if _table_exists(con, "economy_inventory"):
                counts["items"] = con.execute(
                    "SELECT COALESCE(SUM(quantity), 0) FROM economy_inventory"
                ).fetchone()[0]
            if _table_exists(con, "economy_transactions"):
                counts["transactions"] = con.execute(
                    "SELECT COUNT(*) FROM economy_transactions"
                ).fetchone()[0]

        return ExportPreview(
            format="native" if native else "refbot",
            source_scope=scope,
            counts=counts,
            wallet_total=wallet_total,
            bank_total=bank_total,
            charity_balance=charity_balance,
            treasury=treasury,
        )
    finally:
        con.close()


def _load_export(path: str, source_scope: int | None = None) -> dict[str, Any]:
    """Read a whole economy out of the attached file.

    Every user key is converted back to a raw Discord ID here; the import step
    re-keys it for the destination guild. Users whose hash can't be resolved
    are skipped and counted.
    """
    con = _connect(path)
    try:
        native = _table_exists(con, "wallets")
        legacy = _table_exists(con, "economy_accounts")
        if not native and not legacy:
            raise EconImportError("That file doesn't contain a recognised economy.")

        scope = int(source_scope) if source_scope is not None else _detect_scope(con)
        export: dict[str, Any] = {
            "format": "native" if native else "refbot",
            "source_scope": scope,
            "wallets": [],
            "items": [],
            "active_effects": [],
            "item_cooldowns": [],
            "crypto_assets": [],
            "rakeback_balances": [],
            "user_vip": [],
            "loans": [],
            "loan_payments": [],
            "jobs": [],
            "bounties": [],
            "transactions": [],
            "supply": None,
            "charity": None,
            "skipped": 0,
        }
        if native:
            _load_native(con, scope, export)
        else:
            _load_refbot(con, export)
        return export
    finally:
        con.close()


def _load_native(
    con: sqlite3.Connection, scope: int, export: dict[str, Any]
) -> None:
    resolve = _make_resolver(con, scope)

    def user(value: Any) -> int | None:
        raw = resolve(value)
        if raw is None:
            export["skipped"] += 1
        return raw

    wallets: dict[int, dict[str, Any]] = {}
    for row in _rows(con, "wallets", scope):
        raw = user(row.get("user_id"))
        if raw is None:
            continue
        wallets[raw] = {
            "user_id": raw,
            "balance": row.get("balance") or 0,
            "bank_balance": row.get("bank_balance") or 0,
            "wallet_frozen": row.get("wallet_frozen") or 0,
            "client_seed": row.get("client_seed"),
            "nonce": row.get("nonce") or 0,
            "server_seed": row.get("server_seed"),
            "previous_server_seed": row.get("previous_server_seed"),
            "seed_rotated_at": row.get("seed_rotated_at"),
        }
    export["wallets"] = list(wallets.values())

    # Inventory and effects.
    for table, key, columns in (
        ("items", "items", _ITEM_COLS),
        ("active_effects", "active_effects", _EFFECT_COLS),
        ("item_cooldowns", "item_cooldowns", _COOLDOWN_COLS),
        ("crypto_assets", "crypto_assets", _CRYPTO_COLS),
        ("rakeback_balances", "rakeback_balances", _RAKEBACK_COLS),
        ("user_vip", "user_vip", ("user_id", "tier_id", "total_rakeback_earned")),
        ("jobs", "jobs", _JOB_COLS),
    ):
        if not _table_exists(con, table):
            continue
        for row in _rows(con, table, scope):
            raw = user(row.get("user_id"))
            if raw is None:
                continue
            export[key].append(
                {column: row.get(column) for column in columns if column in row}
                | {"user_id": raw}
            )

    # Loans and the payments that point at them.
    loan_ids: set[int] = set()
    if _table_exists(con, "loans"):
        for row in _rows(con, "loans", scope):
            raw = user(row.get("user_id"))
            if raw is None:
                continue
            loan_ids.add(int(row["id"]))
            export["loans"].append(
                {"id": int(row["id"])}
                | {column: row.get(column) for column in _LOAN_COLS if column in row}
                | {"user_id": raw}
            )
    if _table_exists(con, "loan_payments") and loan_ids:
        where, params = _scope_where("user_id", scope)
        for row in con.execute(
            f"SELECT * FROM loan_payments WHERE {where}", params
        ):
            row = dict(row)
            if int(row.get("loan_id") or 0) not in loan_ids:
                continue
            raw = user(row.get("user_id"))
            if raw is None:
                continue
            export["loan_payments"].append(
                {
                    "loan_id": int(row["loan_id"]),
                    "user_id": raw,
                    "payment_amount": row.get("payment_amount"),
                    "payment_date": row.get("payment_date"),
                    "payment_method": row.get("payment_method"),
                    "notes": row.get("notes"),
                }
            )

    # Bounties name up to three users.
    if _table_exists(con, "bounties"):
        if scope:
            where = (
                "target_id LIKE :scope_marker OR issuer_id LIKE :scope_marker "
                "OR claimer_id LIKE :scope_marker"
            )
            params = {"scope_marker": f"%:g{int(scope)}"}
        else:
            where = (
                "(target_id IS NULL OR target_id NOT LIKE '%:g%') "
                "AND (issuer_id IS NULL OR issuer_id NOT LIKE '%:g%') "
                "AND (claimer_id IS NULL OR claimer_id NOT LIKE '%:g%')"
            )
            params = {}
        for row in con.execute(f"SELECT * FROM bounties WHERE {where}", params):
            row = dict(row)
            target = user(row.get("target_id"))
            issuer = user(row.get("issuer_id"))
            claimer = user(row.get("claimer_id")) if row.get("claimer_id") else None
            if target is None or issuer is None:
                continue
            export["bounties"].append(
                {
                    "target_id": target,
                    "issuer_id": issuer,
                    "claimer_id": claimer,
                    "reward": row.get("reward"),
                    "active": row.get("active"),
                    "created_at": row.get("created_at"),
                }
            )

    # The ledger is re-keyed party by party; an unresolvable party drops the row
    # rather than leaving a transaction pointing at nobody.
    for row in _scoped_party_rows(
        con, "transactions", scope, ("from_user_id", "to_user_id")
    ):
        sender = user(row.get("from_user_id")) if row.get("from_user_id") else None
        receiver = user(row.get("to_user_id")) if row.get("to_user_id") else None
        if row.get("from_user_id") and sender is None:
            continue
        if row.get("to_user_id") and receiver is None:
            continue
        export["transactions"].append(
            {
                "from_user_id": sender,
                "to_user_id": receiver,
                "amount": row.get("amount"),
                "description": row.get("description"),
                "timestamp": row.get("timestamp"),
            }
        )

    export["supply"] = _single_scope_row(con, "supply", scope, _SUPPLY_COLS)
    export["charity"] = _single_scope_row(
        con, "charity_funds", scope, _CHARITY_COLS
    )


def _load_refbot(con: sqlite3.Connection, export: dict[str, Any]) -> None:
    """Read the older refbot economy schema."""
    selected = _select_columns(
        con, "economy_accounts", ("user_id", "wallet", "bank", "wallet_frozen")
    )
    for row in con.execute(f"SELECT {selected} FROM economy_accounts"):
        wire = dict(row)
        export["wallets"].append(
            {
                "user_id": int(wire["user_id"]),
                "balance": wire.get("wallet") or 0,
                "bank_balance": wire.get("bank") or 0,
                "wallet_frozen": wire.get("wallet_frozen") or 0,
                "client_seed": None,
                "nonce": 0,
                "server_seed": None,
                "previous_server_seed": None,
                "seed_rotated_at": None,
            }
        )

    if _table_exists(con, "economy_inventory"):
        selected = _select_columns(
            con, "economy_inventory", ("user_id", "item_key", "quantity")
        )
        for row in con.execute(f"SELECT {selected} FROM economy_inventory"):
            wire = dict(row)
            export["items"].append(
                {
                    "user_id": int(wire["user_id"]),
                    "name": str(wire["item_key"]).replace("_", " ").title(),
                    "description": None,
                    "quantity": int(wire.get("quantity") or 0),
                    "item_type": "COLLECTIBLE",
                    "category": "COLLECTIBLE",
                    "rarity": "COMMON",
                    "effect": None,
                    "effect_value": None,
                    "effect_duration": None,
                    "cooldown_seconds": None,
                    "targetable": 0,
                    "daily_limit": None,
                    "global_daily_limit": None,
                    "tradable": 1,
                    "durability": None,
                    "max_uses": None,
                }
            )

    if _table_exists(con, "economy_transactions"):
        selected = _select_columns(
            con,
            "economy_transactions",
            ("user_id", "amount", "description", "created_at"),
        )
        for row in con.execute(f"SELECT {selected} FROM economy_transactions"):
            wire = dict(row)
            export["transactions"].append(
                {
                    "from_user_id": None,
                    "to_user_id": int(wire["user_id"]),
                    "amount": wire.get("amount"),
                    "description": wire.get("description"),
                    "timestamp": wire.get("created_at"),
                }
            )


# ---------------------------------------------------------------------------
# Writing the destination scope
# ---------------------------------------------------------------------------
async def _clear_scope(session, guild_id: int) -> None:
    """Remove every row the destination guild's economy already owns."""
    marker = f"%:g{int(guild_id)}"
    await session.execute(
        text(
            "DELETE FROM loan_payments WHERE user_id LIKE :marker OR loan_id IN "
            "(SELECT id FROM loans WHERE user_id LIKE :marker)"
        ),
        {"marker": marker},
    )
    for table in (
        "items",
        "active_effects",
        "item_cooldowns",
        "crypto_assets",
        "rakeback_balances",
        "user_vip",
        "loans",
        "jobs",
    ):
        await session.execute(
            text(f"DELETE FROM {table} WHERE user_id LIKE :marker"), {"marker": marker}
        )
    await session.execute(
        text(
            "DELETE FROM bounties WHERE target_id LIKE :marker "
            "OR issuer_id LIKE :marker OR claimer_id LIKE :marker"
        ),
        {"marker": marker},
    )
    await session.execute(
        text(
            "DELETE FROM transactions WHERE from_user_id LIKE :marker "
            "OR to_user_id LIKE :marker"
        ),
        {"marker": marker},
    )
    await session.execute(
        text(
            "DELETE FROM trade_logs WHERE from_user_id LIKE :marker "
            "OR to_user_id LIKE :marker"
        ),
        {"marker": marker},
    )
    await session.execute(
        text("DELETE FROM wallets WHERE user_id LIKE :marker"), {"marker": marker}
    )
    await session.execute(
        text("DELETE FROM supply WHERE id = :scope"), {"scope": int(guild_id)}
    )
    await session.execute(
        text("DELETE FROM charity_funds WHERE id = :scope"), {"scope": int(guild_id)}
    )


async def _insert(session, table: str, rows: list[dict[str, Any]]) -> None:
    """Insert a batch of uniformly-shaped dicts."""
    if not rows:
        return
    columns = list(rows[0])
    statement = text(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES "
        f"({', '.join(':' + column for column in columns)})"
    )
    await session.execute(statement, rows)


def _new_serial() -> str:
    """A serial number in the same shape ``generate_item_serial_number`` uses."""
    digest = uuid.uuid4().hex
    return (
        f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-"
        f"{digest[16:20]}-{digest[20:32]}"
    )


async def _write_export(bot, guild_id: int, export: dict[str, Any]) -> dict[str, Any]:
    """Clear the guild scope, then write the imported economy into it."""
    database = bot.database
    guild_id = int(guild_id)

    def scoped(raw: int | None) -> str | None:
        return scoped_user_hash(int(raw), guild_id) if raw is not None else None

    async with database.async_sessionmaker() as session:
        async with session.begin():
            await _clear_scope(session, guild_id)

            wallets = [
                {
                    "wallet_id": uuid.uuid4().hex,
                    "user_id": scoped(row["user_id"]),
                    "balance": _num(row.get("balance")) or 0,
                    "bank_balance": _num(row.get("bank_balance")) or 0,
                    "wallet_frozen": int(bool(row.get("wallet_frozen"))),
                    "client_seed": row.get("client_seed"),
                    "nonce": int(row.get("nonce") or 0),
                    "server_seed": row.get("server_seed"),
                    "previous_server_seed": row.get("previous_server_seed"),
                    "seed_rotated_at": row.get("seed_rotated_at"),
                }
                for row in export["wallets"]
            ]
            wallet_users = {row["user_id"] for row in export["wallets"]}

            # Items and effects reference a wallet, so a user who only appears in
            # one of those tables still needs a zero-balance wallet to hang from.
            referenced: set[int] = set(wallet_users)
            for key in (
                "items",
                "active_effects",
                "item_cooldowns",
                "crypto_assets",
                "rakeback_balances",
                "user_vip",
                "loans",
                "jobs",
            ):
                referenced.update(
                    row["user_id"] for row in export.get(key, []) if "user_id" in row
                )
            for row in export.get("bounties", []):
                referenced.update(
                    value
                    for value in (row.get("target_id"), row.get("issuer_id"), row.get("claimer_id"))
                    if value is not None
                )
            for row in export.get("transactions", []):
                referenced.update(
                    value
                    for value in (row.get("from_user_id"), row.get("to_user_id"))
                    if value is not None
                )
            for raw in referenced - wallet_users:
                wallets.append(
                    {
                        "wallet_id": uuid.uuid4().hex,
                        "user_id": scoped(raw),
                        "balance": 0,
                        "bank_balance": 0,
                        "wallet_frozen": 0,
                        "client_seed": uuid.uuid4().hex[:32],
                        "nonce": 0,
                        "server_seed": None,
                        "previous_server_seed": None,
                        "seed_rotated_at": None,
                    }
                )

            await _insert(session, "wallets", wallets)

            # Balance and history views name members through this mapping.
            identities = [
                {"user_hash": scoped(raw), "user_id": int(raw)}
                for raw in sorted(referenced)
            ]
            if identities:
                await session.execute(
                    text(
                        "INSERT OR REPLACE INTO economy_identities "
                        "(user_hash, user_id) VALUES (:user_hash, :user_id)"
                    ),
                    identities,
                )

            await _insert(
                session,
                "items",
                [
                    {
                        "user_id": scoped(row["user_id"]),
                        "name": row.get("name"),
                        "serial_number": _new_serial(),
                        "description": row.get("description"),
                        "quantity": int(row.get("quantity") or 1),
                        "item_type": row.get("item_type") or "COLLECTIBLE",
                        "category": row.get("category") or "COLLECTIBLE",
                        "rarity": row.get("rarity") or "COMMON",
                        "effect": row.get("effect"),
                        "effect_value": _num(row.get("effect_value")),
                        "effect_duration": row.get("effect_duration"),
                        "cooldown_seconds": row.get("cooldown_seconds"),
                        "targetable": int(bool(row.get("targetable"))),
                        "daily_limit": row.get("daily_limit"),
                        "global_daily_limit": row.get("global_daily_limit"),
                        "tradable": int(bool(row.get("tradable", 1))),
                        "durability": row.get("durability"),
                        "max_uses": row.get("max_uses"),
                    }
                    for row in export.get("items", [])
                ],
            )
            await _insert(
                session,
                "active_effects",
                [
                    {
                        "user_id": scoped(row["user_id"]),
                        "effect_type": row.get("effect_type"),
                        "effect_value": _num(row.get("effect_value")) or 0,
                        "source_item_name": row.get("source_item_name"),
                        "expires_at": row.get("expires_at"),
                        "created_at": row.get("created_at"),
                    }
                    for row in export.get("active_effects", [])
                ],
            )
            await _insert(
                session,
                "item_cooldowns",
                [
                    {
                        "user_id": scoped(row["user_id"]),
                        "item_name": row.get("item_name"),
                        "cooldown_expiry": row.get("cooldown_expiry"),
                    }
                    for row in export.get("item_cooldowns", [])
                ],
            )
            await _insert(
                session,
                "crypto_assets",
                [
                    {
                        "user_id": scoped(row["user_id"]),
                        "symbol": row.get("symbol"),
                        "amount": _num(row.get("amount")) or 0,
                        "purchase_price": _num(row.get("purchase_price")) or 0,
                        "purchase_date": row.get("purchase_date"),
                    }
                    for row in export.get("crypto_assets", [])
                ],
            )
            await _insert(
                session,
                "rakeback_balances",
                [
                    {
                        "user_id": scoped(row["user_id"]),
                        "accumulated": _num(row.get("accumulated")) or 0,
                        "last_claim": row.get("last_claim"),
                        "total_claimed": _num(row.get("total_claimed")) or 0,
                    }
                    for row in export.get("rakeback_balances", [])
                ],
            )
            # VIP tiers are a shared catalogue, so only rows whose tier still
            # exists here can be written without breaking the foreign key.
            tier_ids = {
                row[0]
                for row in await session.execute(text("SELECT id FROM vip_tiers"))
            }
            await _insert(
                session,
                "user_vip",
                [
                    {
                        "user_id": scoped(row["user_id"]),
                        "tier_id": row.get("tier_id"),
                        "total_rakeback_earned": _num(
                            row.get("total_rakeback_earned")
                        )
                        or 0,
                    }
                    for row in export.get("user_vip", [])
                    if row.get("tier_id") in tier_ids
                ],
            )
            await _insert(
                session,
                "jobs",
                [
                    {
                        "user_id": scoped(row["user_id"]),
                        "title": row.get("title"),
                        "base_salary": _num(row.get("base_salary")) or 0,
                        "days_employed": int(row.get("days_employed") or 0),
                        "streak": int(row.get("streak") or 0),
                        "last_worked": row.get("last_worked"),
                        "hired_at": row.get("hired_at"),
                    }
                    for row in export.get("jobs", [])
                ],
            )

            # Loans need fresh primary keys, and their payments follow them.
            loan_id_map: dict[int, int] = {}
            if export.get("loans"):
                next_id = (
                    await session.execute(text("SELECT COALESCE(MAX(id), 0) FROM loans"))
                ).scalar() + 1
                for source in export["loans"]:
                    loan_id_map[int(source["id"])] = next_id
                    next_id += 1
                await _insert(
                    session,
                    "loans",
                    [
                        {
                            "id": loan_id_map[int(row["id"])],
                            "user_id": scoped(row["user_id"]),
                            "principal": _num(row.get("principal")) or 0,
                            "interest_rate": _num(row.get("interest_rate")) or 0,
                            "total_repay": _num(row.get("total_repay")) or 0,
                            "amount_paid": _num(row.get("amount_paid")) or 0,
                            "defaulted_date": row.get("defaulted_date"),
                            "due_date": row.get("due_date"),
                            "status": row.get("status"),
                        }
                        for row in export["loans"]
                    ],
                )
            if export.get("loan_payments"):
                next_payment = (
                    await session.execute(
                        text("SELECT COALESCE(MAX(id), 0) FROM loan_payments")
                    )
                ).scalar() + 1
                payments = []
                for row in export["loan_payments"]:
                    loan_id = loan_id_map.get(int(row.get("loan_id") or 0))
                    if loan_id is None:
                        continue
                    payments.append(
                        {
                            "id": next_payment,
                            "loan_id": loan_id,
                            "user_id": scoped(row["user_id"]),
                            "payment_amount": _num(row.get("payment_amount")) or 0,
                            "payment_date": row.get("payment_date"),
                            "payment_method": row.get("payment_method"),
                            "notes": row.get("notes"),
                        }
                    )
                    next_payment += 1
                await _insert(session, "loan_payments", payments)

            await _insert(
                session,
                "bounties",
                [
                    {
                        "target_id": scoped(row["target_id"]),
                        "issuer_id": scoped(row["issuer_id"]),
                        "claimer_id": scoped(row.get("claimer_id")),
                        "reward": _num(row.get("reward")) or 0,
                        "active": int(bool(row.get("active", 1))),
                        "created_at": row.get("created_at"),
                    }
                    for row in export.get("bounties", [])
                ],
            )
            await _insert(
                session,
                "transactions",
                [
                    {
                        "id": uuid.uuid4().hex,
                        "from_user_id": scoped(row.get("from_user_id")),
                        "to_user_id": scoped(row.get("to_user_id")),
                        "amount": _num(row.get("amount")) or 0,
                        "description": row.get("description"),
                        "timestamp": row.get("timestamp"),
                    }
                    for row in export.get("transactions", [])
                ],
            )

            if export.get("supply"):
                supply = export["supply"]
                await session.execute(
                    text(
                        "INSERT OR REPLACE INTO supply "
                        "(id, total_supply, circulating, treasury) "
                        "VALUES (:id, :total_supply, :circulating, :treasury)"
                    ),
                    {
                        "id": guild_id,
                        "total_supply": _num(supply.get("total_supply")) or 0,
                        "circulating": _num(supply.get("circulating")) or 0,
                        "treasury": _num(supply.get("treasury")) or 0,
                    },
                )
            if export.get("charity"):
                charity = export["charity"]
                await session.execute(
                    text(
                        "INSERT OR REPLACE INTO charity_funds "
                        "(id, balance, enabled, claim_threshold, min_claim, "
                        "max_claim, cooldown_seconds, total_donated, total_claimed) "
                        "VALUES (:id, :balance, :enabled, :claim_threshold, "
                        ":min_claim, :max_claim, :cooldown_seconds, "
                        ":total_donated, :total_claimed)"
                    ),
                    {
                        "id": guild_id,
                        "balance": _num(charity.get("balance")) or 0,
                        "enabled": int(bool(charity.get("enabled", 1))),
                        "claim_threshold": _num(charity.get("claim_threshold")) or 0,
                        "min_claim": _num(charity.get("min_claim")) or 0,
                        "max_claim": _num(charity.get("max_claim")) or 0,
                        "cooldown_seconds": int(charity.get("cooldown_seconds") or 0),
                        "total_donated": _num(charity.get("total_donated")) or 0,
                        "total_claimed": _num(charity.get("total_claimed")) or 0,
                    },
                )

    return {
        "wallets": len(wallets),
        "items": len(export.get("items", [])),
        "transactions": len(export.get("transactions", [])),
        "skipped": export.get("skipped", 0),
        "charity": _num((export.get("charity") or {}).get("balance")) or 0,
        "treasury": _num((export.get("supply") or {}).get("treasury")),
        "has_supply": bool(export.get("supply")),
    }


async def import_export(
    bot, guild_id: int, path: str, source_scope: int | None = None
) -> dict[str, Any]:
    """Import ``path`` into the economy of ``guild_id``.

    The guild is switched onto its own economy if it wasn't already, because a
    server still on the shared one would never read the rows just written.
    """
    guild_id = int(guild_id)
    export = await asyncio.to_thread(_load_export, path, source_scope)

    with use_scope(guild_id):
        result = await _write_export(bot, guild_id, export)
        if not result["has_supply"]:
            # The older schema has no treasury/supply record of its own, so keep
            # the destination's treasury and total the imported wallets up.
            await bot.database.update_supply()

    settings = getattr(bot, "dash_settings", None)
    if settings is not None:
        await settings.set_flag(GUILD_ECONOMY_KEY, True, guild_id=guild_id)

    metrics = getattr(bot.database, "_latest_metrics", None)
    if isinstance(metrics, dict):
        metrics.pop(guild_id, None)

    result["source_scope"] = export.get("source_scope")
    result["format"] = export.get("format")
    return result


# ---------------------------------------------------------------------------
# Vault collections (vault_data.json)
# ---------------------------------------------------------------------------
def _vault_users(data: Any, scope: int) -> dict[str, dict]:
    """The owned-collection records belonging to one economy scope."""
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, dict):
        raise EconImportError(
            "That JSON isn't a vault export — it has no `users` block."
        )
    scope = int(scope)
    prefix = f"{scope}:"
    records: dict[str, dict] = {}
    for raw_key, record in users.items():
        key = str(raw_key)
        if key.startswith(prefix):
            user_id = key[len(prefix):]
        elif scope == 0 and key.isdigit():
            # Pre-scope files keyed members by their bare id.
            user_id = key
        else:
            continue
        if not user_id.isdigit() or not isinstance(record, dict):
            continue
        records[user_id] = record
    return records


def _vault_scopes(data: Any) -> list[int]:
    """The economy scopes that have collections in a vault file."""
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, dict):
        return []
    scopes: set[int] = set()
    for raw_key in users:
        key = str(raw_key)
        if ":" in key:
            head = key.split(":", 1)[0]
            if head.isdigit():
                scopes.add(int(head))
        elif key.isdigit():
            # Pre-scope files keyed members by their bare id.
            scopes.add(0)
    return sorted(scopes)


def _detect_vault_scope(data: Any) -> int:
    """Which scope to import when the caller didn't name one."""
    scopes = _vault_scopes(data)
    if 0 in scopes or not scopes:
        return 0
    if len(scopes) == 1:
        return scopes[0]
    return 0


def inspect_vault(path: str, source_scope: int | None = None) -> VaultPreview:
    """Read an attached ``vault_data.json`` for the confirmation card."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise EconImportError(f"Could not read that vault JSON: {exc}") from exc

    if source_scope is None:
        source_scope = _detect_vault_scope(data)
    records = _vault_users(data, source_scope)
    if not records:
        scopes = [str(scope) for scope in _vault_scopes(data)]
        hint = f" Scopes in the file: {', '.join(scopes)}." if scopes else ""
        raise EconImportError(
            f"That vault file has no collections for economy scope "
            f"`{int(source_scope)}`.{hint} Pass the source server ID as the "
            "second argument to pick one."
        )

    market = (data.get("markets") or {}).get(str(int(source_scope)))
    cards = sum(
        len(record.get("items") or {})
        for record in records.values()
        if isinstance(record.get("items"), dict)
    )
    return VaultPreview(
        source_scope=int(source_scope),
        users=len(records),
        cards=cards,
        has_market=isinstance(market, dict),
    )


def merge_vault_scope(
    data: dict[str, Any],
    target_scope: int,
    records: dict[str, dict],
    market: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Replace one scope's collections in ``data`` with ``records``.

    Everything outside ``<target_scope>:*`` is left exactly as it was: other
    servers' collections, the shared economy, the catalog, leaked-song flags
    and live auctions.
    """
    users = data.setdefault("users", {})
    if not isinstance(users, dict):
        users = {}
        data["users"] = users

    prefix = f"{int(target_scope)}:"
    for key in [key for key in users if str(key).startswith(prefix)]:
        users.pop(key, None)
    for user_id, record in records.items():
        users[f"{prefix}{int(user_id)}"] = copy.deepcopy(record)

    if market is not None:
        markets = data.setdefault("markets", {})
        if isinstance(markets, dict):
            markets[str(int(target_scope))] = copy.deepcopy(market)

    cards = sum(
        len(record.get("items") or {})
        for record in records.values()
        if isinstance(record.get("items"), dict)
    )
    return {"users": len(records), "cards": cards, "market": market is not None}


async def import_vault(
    bot, guild_id: int, path: str, source_scope: int | None = None
) -> dict[str, Any]:
    """Copy the source scope's vault collections into ``guild_id``'s scope."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise EconImportError(f"Could not read that vault JSON: {exc}") from exc

    if source_scope is None:
        source_scope = _detect_vault_scope(data)
    records = _vault_users(data, source_scope)
    market = (data.get("markets") or {}).get(str(int(source_scope)))

    cog = bot.get_cog("Vault")
    store = getattr(cog, "store", None)
    if store is None or not hasattr(store, "apply_import"):
        raise EconImportError(
            "The Vault cog is not loaded, so its collections can't be written."
        )
    result = await store.apply_import(records, int(guild_id), market)
    result["source_scope"] = int(source_scope)
    return result
