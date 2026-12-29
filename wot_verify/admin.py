"""Private administrator statistics and explicit import of existing players."""

import asyncio
import io
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import batched

import aiohttp
import discord
from discord import app_commands

from .nicknames import display_name, nickname_limit, without_birthday_candles
from .reports import text as safe_text
from .statistics import _snapshot, local_statistics
from .wargaming import BATCH_SIZE, CONTACT_RANKS

IO_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, ValueError, TimeoutError)
log = logging.getLogger(__name__)
PROGRESS_INTERVAL = 10
DISCORD_TIMEOUT = 15
OPERATION_TIMEOUT = 600
OPERATION_COOLDOWN = 60
LIVE_KEYS = (
    "members_checked",
    "linked_present",
    "linked_absent",
    "player_roles",
    "visitor_roles",
    "contact_roles",
    "players_unlinked",
    "linked_without_player",
    "player_visitor",
    "contact_without_player",
    "reservation_without_role",
    "role_without_reservation",
    "clan_changed",
    "rank_lost",
    "tag_mismatch",
    "nickname_mismatch",
    "wg_unknown",
    "importable",
    "desynchronized",
    "identity_conflict",
    "contact_conflict",
    "imported",
    "already_linked",
    "contacts_importable",
    "contacts_imported",
    "visitor_removed",
    "visitor_failed",
    "changed_during_scan",
    "import_failed",
    "unsafe_role",
)
REPORT_ERRORS = frozenset(
    {
        "clan_changed",
        "rank_lost",
        "tag_mismatch",
        "nickname_mismatch",
        "wg_unknown",
        "desynchronized",
        "identity_conflict",
        "contact_conflict",
        "visitor_failed",
        "changed_during_scan",
        "import_failed",
        "unsafe_role",
    }
)

ERROR_METRICS = REPORT_ERRORS | {
    "sync_clan",
    "sync_technical",
    "failures",
    "repeated_failures",
    "failure_total",
    "failure_max",
    "tags_pending",
    "orphan_contacts",
    "players_unlinked",
    "linked_without_player",
    "player_visitor",
    "contact_without_player",
    "reservation_without_role",
    "role_without_reservation",
}
NAME_ERRORS = {"nickname_mismatch", "tag_mismatch", "desynchronized"}


def role_ids(member):
    return {role.id for role in member.roles}


def nickname_parts(name):
    name = without_birthday_candles(name)
    suffix = re.fullmatch(r"(.+) \[([A-Za-z0-9_-]{2,5})\]", name)
    return (suffix[1], suffix[2]) if suffix else (name, None)


@dataclass
class Review:
    member_id: int
    name: str
    roles: set
    account_id: int | None = None
    nickname: str | None = None
    clan: tuple | None = None
    valid: bool = False
    contact_valid: bool = False
    linked: bool = False
    reasons: list = field(default_factory=list)
    protected: str | None = None

    def classify_nickname(self, member):
        # Only a verified link makes a protected display name informational.
        # Keep valid/contact_valid strict for import and conflict checks.
        if NAME_ERRORS.intersection(self.reasons) and (limit := nickname_limit(member)):
            self.protected = limit
            self.reasons = [key for key in self.reasons if key not in NAME_ERRORS]


class Inspection:
    def __init__(self, bot):
        self.bot = bot
        self.metrics = dict.fromkeys(LIVE_KEYS, 0)
        self.reviews = []
        self.complete = False
        self.discord_complete = False
        self.members = {}
        self.total = 0
        self.processed = 0
        self.partial = False
        self.enumerating = True
        with _snapshot(bot.store.db):
            self.links = {
                row["discord_id"]: dict(row) for row in bot.store.db.execute("SELECT * FROM links")
            }
            self.issues = {
                row["discord_id"]: row
                for row in bot.store.db.execute(
                    """SELECT discord_id, kind, reason, failures, clan_reason FROM links
                       LEFT JOIN sync_issues USING (discord_id)
                       LEFT JOIN audit_failures USING (discord_id)
                       LEFT JOIN clan_sync_reviews USING (discord_id)
                       WHERE kind IS NOT NULL OR failures>0 OR clan_reason IS NOT NULL"""
                )
            }
            self.contacts = {
                row["discord_id"]: dict(row)
                for row in bot.store.db.execute("SELECT * FROM clan_contacts")
            }

    async def lookup(self, members, absent=()):
        names, ids = [], []
        for member in members:
            link = self.links.get(member.id)
            if link is None:
                names.append(nickname_parts(display_name(member))[0])
            elif link["region"] == self.bot.config.region:
                ids.append(link["account_id"])
        clan_ids = [
            self.links[i]["account_id"]
            for i in absent
            if self.links[i]["region"] == self.bot.config.region
        ]
        return await self.bot.wg.lookup(names, ids, clan_ids=clan_ids)

    async def review(self, member, link=None, *, wg=None):
        wg = self.bot.wg if wg is None else wg
        config = self.bot.config
        roles = role_ids(member)
        result = Review(member.id, display_name(member), roles, linked=link is not None)
        base, tag = nickname_parts(result.name)
        if config.role_id in roles:
            try:
                self.bot.role(member)
            except ValueError:
                result.reasons.append("unsafe_role")
                return result
        has_contact = getattr(config, "clan_role_id", 0) in roles
        if has_contact:
            try:
                self.bot.contact_role(member)
            except ValueError:
                result.reasons.append("unsafe_role")
        try:
            if link is None:
                match = await wg.find_exact(base)
                if match is None:
                    result.reasons.append("desynchronized")
                    return result
                result.account_id, result.nickname = match
            else:
                if link["region"] != config.region:
                    result.reasons.append("wg_unknown")
                    return result
                result.account_id = link["account_id"]
                result.nickname = await wg.nickname(result.account_id)
            try:
                result.clan = await wg.clan_membership(result.account_id)
            except IO_ERRORS:
                result.reasons.append("wg_unknown")
                return result
        except IO_ERRORS:
            result.reasons.append("wg_unknown")
            return result
        if tag is not None and (result.clan is None or tag != result.clan[2]):
            result.reasons.append("tag_mismatch")
        expected = result.nickname
        if has_contact and result.clan:
            expected += f" [{result.clan[2]}]"
        if without_birthday_candles(result.name) != expected:
            result.reasons.append("nickname_mismatch")
        # Search is case insensitive, but no fuzzy or partial nickname is accepted.
        result.valid = (
            base.casefold() == result.nickname.casefold() and "tag_mismatch" not in result.reasons
        )
        if not result.valid:
            result.reasons.append("desynchronized")
        if has_contact or member.id in self.contacts:
            if result.clan is None:
                result.reasons.append("clan_changed")
            else:
                if result.clan[1] not in CONTACT_RANKS:
                    result.reasons.append("rank_lost")
                if tag != result.clan[2] and "tag_mismatch" not in result.reasons:
                    result.reasons.append("tag_mismatch")
                reservation = self.contacts.get(member.id)
                if reservation and (reservation["region"], reservation["clan_id"]) != (
                    config.region,
                    result.clan[0],
                ):
                    result.reasons.append("clan_changed")
                result.contact_valid = (
                    has_contact
                    and result.valid
                    and tag == result.clan[2]
                    and result.clan[1] in CONTACT_RANKS
                    and "clan_changed" not in result.reasons
                    and "unsafe_role" not in result.reasons
                )
        if result.linked:
            result.classify_nickname(member)
        return result

    async def review_absent_contact(self, discord_id, *, wg=None):
        wg = self.bot.wg if wg is None else wg
        link = self.links[discord_id]
        result = Review(discord_id, "", set(), account_id=link["account_id"], linked=True)
        result.reasons.append("linked_absent")
        if link["region"] != self.bot.config.region:
            result.reasons.append("wg_unknown")
            return result
        try:
            result.clan = await wg.clan_membership(link["account_id"])
        except IO_ERRORS:
            result.reasons.append("wg_unknown")
            return result
        reservation = self.contacts[discord_id]
        if result.clan is None or (reservation["region"], reservation["clan_id"]) != (
            self.bot.config.region,
            result.clan[0],
        ):
            result.reasons.append("clan_changed")
        if result.clan is not None and result.clan[1] not in CONTACT_RANKS:
            result.reasons.append("rank_lost")
        return result

    async def scan(self, guild):
        await asyncio.sleep(0)
        try:
            async for member in guild.fetch_members(limit=None):
                self.members[member.id] = member
        except IO_ERRORS:
            self.partial = True
        else:
            self.discord_complete = True
        self.enumerating = False
        self.metrics["members_checked"] = len(self.members)
        config = self.bot.config
        clan_role = getattr(config, "clan_role_id", 0)
        visitor_role = getattr(config, "visitor_role_id", 0)
        for member in self.members.values():
            roles = role_ids(member)
            player, contact = config.role_id in roles, clan_role in roles
            self.metrics["player_roles"] += player
            self.metrics["visitor_roles"] += visitor_role in roles
            self.metrics["contact_roles"] += contact
            self.metrics["players_unlinked"] += player and member.id not in self.links
            self.metrics["player_visitor"] += player and visitor_role in roles
            self.metrics["contact_without_player"] += contact and not player
            self.metrics["role_without_reservation"] += contact and member.id not in self.contacts
        for discord_id in self.links:
            member = self.members.get(discord_id)
            if member is not None:
                self.metrics["linked_present"] += 1
                self.metrics["linked_without_player"] += config.role_id not in role_ids(member)
            elif self.discord_complete:
                self.metrics["linked_absent"] += 1
        for discord_id in self.contacts:
            member = self.members.get(discord_id)
            if member is not None:
                self.metrics["reservation_without_role"] += clan_role not in role_ids(member)
            elif self.discord_complete:
                self.metrics["reservation_without_role"] += 1
        targets = [
            m
            for m in self.members.values()
            if not m.bot
            and (m.id in self.links or config.role_id in role_ids(m) or clan_role in role_ids(m))
        ]
        absent_contacts = (
            [i for i in self.contacts if i in self.links and i not in self.members]
            if self.discord_complete
            else []
        )
        self.total = len(targets) + len(absent_contacts)
        rows = [(member.id, member) for member in targets]
        rows.extend((discord_id, None) for discord_id in absent_contacts)
        for group in batched(rows, BATCH_SIZE):
            wg = await self.lookup(
                [member for _, member in group if member is not None],
                [discord_id for discord_id, member in group if member is None],
            )
            for discord_id, member in group:
                review = (
                    await self.review(member, self.links.get(discord_id), wg=wg)
                    if member is not None
                    else await self.review_absent_contact(discord_id, wg=wg)
                )
                self.reviews.append(review)
                self.processed += 1
                for reason in set(review.reasons):
                    if reason != "linked_absent":
                        self.metrics[reason] += 1
            # Yield even when the snapshot answers without network I/O.
            await asyncio.sleep(0)
        self.resolve_conflicts()
        self.complete = self.discord_complete

    def resolve_conflicts(self):
        config = self.bot.config
        eligible = [r for r in self.reviews if r.valid and config.role_id in r.roles]
        players = [r for r in self.reviews if config.role_id in r.roles]
        accounts = Counter(r.account_id for r in players if r.account_id is not None)
        names = Counter(nickname_parts(r.name)[0].casefold() for r in players)
        owners = {(r["region"], r["account_id"]): i for i, r in self.links.items()}
        clan_owners = {(r["region"], r["clan_id"]): i for i, r in self.contacts.items()}
        for review in eligible:
            owner = owners.get((config.region, review.account_id))
            if (owner is not None and owner != review.member_id) or (
                owner is None
                and (
                    accounts[review.account_id] > 1
                    or names[nickname_parts(review.name)[0].casefold()] > 1
                )
            ):
                review.valid = False
                review.reasons.append("identity_conflict")
                self.metrics["identity_conflict"] += 1
                continue
            self.metrics["already_linked" if review.linked else "importable"] += 1
        eligible = [r for r in eligible if r.valid]
        clans = Counter(r.clan[0] for r in eligible if r.contact_valid)
        for review in eligible:
            if review.contact_valid:
                owner = clan_owners.get((config.region, review.clan[0]))
                if (owner is not None and owner != review.member_id) or (
                    owner is None and clans[review.clan[0]] > 1
                ):
                    review.contact_valid = False
                    review.reasons.append("contact_conflict")
                    self.metrics["contact_conflict"] += 1
                elif review.member_id not in self.contacts:
                    self.metrics["contacts_importable"] += 1

    async def apply(self):
        # A partial Discord enumeration cannot establish duplicate candidates safely.
        if not self.complete:
            return
        pending = []
        for review in self.reviews:
            if not review.valid or self.bot.config.role_id not in review.roles:
                continue
            needs_contact = review.contact_valid and (
                review.member_id not in self.contacts
                or f" [{review.clan[2]}]" not in self.bot.store.contact_tags(review.member_id)
            )
            if (
                review.linked
                and not needs_contact
                and getattr(self.bot.config, "visitor_role_id", 0) not in review.roles
            ):
                # The scan already checked this player. Rechecking completed rows
                # here can consume every retry's deadline before pending imports.
                continue
            pending.append(review)
        for group in batched(pending, BATCH_SIZE):
            fresh = {}
            for review in group:
                try:
                    fresh[review.member_id] = await self.bot.member(review.member_id)
                except IO_ERRORS:
                    self.metrics["import_failed"] += 1
                    review.reasons.append("import_failed")
            wg = await self.lookup(list(fresh.values()))
            for review in group:
                if review.member_id in fresh:
                    await self.apply_review(review, fresh[review.member_id], wg)
            birthdays = getattr(self.bot, "birthdays", None)
            if birthdays is not None:
                imported = [self.bot.store.get(review.member_id) for review in group]
                await birthdays.collect([row for row in imported if row is not None])

    async def apply_review(self, review, fresh, wg):
        try:
            checked = await self.review(fresh, self.links.get(review.member_id), wg=wg)
            if "wg_unknown" in checked.reasons:
                self.metrics["wg_unknown"] += 1
                self.metrics["import_failed"] += 1
                review.reasons.extend(["wg_unknown", "import_failed"])
                return
            if "unsafe_role" in checked.reasons and not checked.valid:
                self.metrics["unsafe_role"] += 1
                self.metrics["import_failed"] += 1
                review.reasons.extend(["unsafe_role", "import_failed"])
                return
            async with self.bot.lock:
                fresh = await self.bot.member(review.member_id)
                if (
                    role_ids(fresh) != review.roles
                    or without_birthday_candles(display_name(fresh))
                    != without_birthday_candles(review.name)
                    or not checked.valid
                    or checked.account_id != review.account_id
                    or (
                        review.contact_valid
                        and (not checked.contact_valid or checked.clan != review.clan)
                    )
                ):
                    self.metrics["changed_during_scan"] += 1
                    review.reasons.append("changed_during_scan")
                    return
                current = self.bot.store.get(review.member_id)
                snapshot = self.links.get(review.member_id)
                if (dict(current) if current else None) != snapshot:
                    self.metrics["changed_during_scan"] += 1
                    review.reasons.append("changed_during_scan")
                    return
                had_contact = self.bot.store.contact(review.member_id) is not None
                try:
                    self.bot.role(fresh)
                except ValueError:
                    self.metrics["unsafe_role"] += 1
                    review.reasons.append("unsafe_role")
                    return
                # A clan conflict never prevents an independently valid player link.
                clan = checked.clan if review.contact_valid else None
                if clan:
                    try:
                        self.bot.contact_role(fresh)
                    except ValueError:
                        clan = None
                        self.metrics["unsafe_role"] += 1
                        review.reasons.append("unsafe_role")
                if clan:
                    owner = self.bot.store.clan_contact(self.bot.config.region, clan[0])
                    existing = self.bot.store.contact(review.member_id)
                    if (owner and owner["discord_id"] != review.member_id) or (
                        existing
                        and (existing["region"], existing["clan_id"])
                        != (self.bot.config.region, clan[0])
                    ):
                        clan = None
                        review.reasons.append("contact_conflict")
                        self.metrics["contact_conflict"] += 1
                self.bot.store.import_player(
                    review.member_id,
                    self.bot.config.region,
                    checked.account_id,
                    checked.nickname,
                    clan_id=clan[0] if clan else None,
                    tag=clan[2] if clan else None,
                )
                if current is None:
                    self.metrics["imported"] += 1
                    review.reasons.append("imported")
                    previous = set(review.reasons)
                    review.classify_nickname(fresh)
                    for key in previous.difference(review.reasons):
                        self.metrics[key] -= 1
                if clan and not had_contact:
                    self.metrics["contacts_imported"] += 1
                    review.reasons.append("contacts_imported")
                if getattr(self.bot.config, "visitor_role_id", 0) in role_ids(fresh):
                    try:
                        await self.bot.sync_visitor_role(fresh, player=True)
                    except IO_ERRORS:
                        self.metrics["visitor_failed"] += 1
                        review.reasons.append("visitor_failed")
                    else:
                        self.metrics["visitor_removed"] += 1
                        review.reasons.append("visitor_removed")
        except IO_ERRORS:
            self.metrics["import_failed"] += 1
            review.reasons.append("import_failed")


def report_name(name):
    # Bound legacy values too, so one card always fits in a Discord embed.
    return safe_text(" ".join(name.split())[:64])


def review_action(reasons, kind, linked, *, rename_blocked):
    if "identity_conflict" in reasons:
        return "admin_check_identity"
    if "unsafe_role" in reasons:
        return "admin_check_logs"
    if "clan_name_long" in reasons:
        return "admin_check_length"
    if reasons & {"role_without_reservation", "reservation_without_role"}:
        return "admin_check_reservation"
    if reasons & {"rank_lost", "clan_changed", "contact_conflict"}:
        return "admin_check_contact"
    if "linked_absent" in reasons:
        return "admin_check_absent"
    if "visitor_failed" in reasons:
        return "admin_check_visitor_blocked" if rename_blocked else "admin_check_visitor"
    if kind == "technical":
        return "admin_check_logs"
    if "wg_unknown" in reasons or "changed_during_scan" in reasons:
        return "admin_check_again"
    if rename_blocked:
        return "admin_check_nickname"
    return "admin_check_resync" if linked else "admin_check_identity"


def highlight(line, styled):
    return f"🔴 **{line}**" if styled else line


def error_cards(bot, inspection, *, styled=False):
    reviews = {review.member_id: review for review in inspection.reviews}
    # A partial scan may not have reached a player with a stored failure.
    unchecked = inspection.issues.keys() - reviews.keys()
    for member_id in unchecked:
        member = inspection.members.get(member_id)
        name = display_name(member) if member else ""
        reviews[member_id] = Review(member_id, name, role_ids(member) if member else set())
    for review in sorted(reviews.values(), key=lambda r: (r.name.casefold(), r.member_id)):
        reasons = [key for key in dict.fromkeys(review.reasons) if key in REPORT_ERRORS]
        issue = inspection.issues.get(review.member_id)
        stored = inspection.links.get(review.member_id)
        linked = stored is not None or "imported" in review.reasons
        member = inspection.members.get(review.member_id)
        has_contact = getattr(bot.config, "clan_role_id", 0) in review.roles
        reserved = review.member_id in inspection.contacts or "contacts_imported" in review.reasons
        if member and has_contact and bot.config.role_id not in review.roles:
            reasons.append("contact_without_player")
        if (
            member
            and (linked or reasons)
            and has_contact != reserved
            and "unsafe_role" not in reasons
        ):
            reasons.append(
                "role_without_reservation" if has_contact else "reservation_without_role"
            )
        nickname = review.nickname or (stored["nickname"] if stored else None)
        account_id = review.account_id or (stored["account_id"] if stored else None)
        absent = "linked_absent" in review.reasons or (
            not review.name and inspection.discord_complete
        )
        card = [
            bot.t("admin_player_error").format(
                discord_name=report_name(review.name)
                if review.name
                else bot.t("admin_discord_absent" if absent else "status_unknown"),
                discord_id=review.member_id,
                wg_label=bot.t("admin_wot_stored") if stored and not review.nickname else "WoT",
                wg_name=report_name(nickname) if nickname else bot.t("status_unknown"),
                account_id=account_id or "—",
            )
        ]
        clan_reason = issue["clan_reason"] if issue else None
        if (
            stored
            and review.nickname
            and review.clan
            and has_contact
            and reserved
            and not {"rank_lost", "clan_changed"}.intersection(reasons)
        ):
            target = f"{review.nickname} [{review.clan[2]}]"
            if len(target) > 32:
                reasons.append("clan_name_long")
            elif "tag_mismatch" in reasons:
                card.append(f"{bot.t('status_expected_nickname')} · {report_name(target)}")
        if not reasons and not issue:
            continue
        kind = None
        if clan_reason:
            detail = bot.t(
                "metric_" + clan_reason if clan_reason in REPORT_ERRORS else "sync_" + clan_reason
            )
            card.append(highlight(bot.t("admin_sync_clan").format(detail=detail), styled))
        if issue and (issue["kind"] or issue["failures"]):
            kind = issue["kind"] or "legacy"
            reason = issue["reason"] or "unknown"
            detail = bot.t("sync_" + reason)
            line = bot.t("admin_sync_" + kind).format(detail=detail, count=issue["failures"])
            card.append(highlight(line, styled))
        rename_blocked = False
        if linked and member and "nickname_mismatch" in reasons:
            me = getattr(member.guild, "me", None)
            if me is not None and not me.guild_permissions.manage_nicknames:
                rename_blocked = True
                card.append(highlight("• " + bot.t("sync_missing_nickname_permission"), styled))
        wrong_region = stored is not None and stored["region"] != bot.config.region
        if wrong_region:
            detail = bot.t("admin_wrong_region").format(
                stored=report_name(stored["region"].upper()), allowed=bot.config.region.upper()
            )
            card.append(highlight("• " + detail, styled))
            # Keep the unavailable count, but show the specific cause on this card.
            if "wg_unknown" in reasons:
                reasons.remove("wg_unknown")
        for reason in reasons:
            if reason != clan_reason:
                label = "sync_clan_name_long" if reason == "clan_name_long" else "metric_" + reason
                card.append(highlight("• " + bot.t(label), styled))
        if absent:
            reasons.append("linked_absent")
        # Use the saved clan finding for advice only if the live check was inconclusive.
        if clan_reason and review.clan is None and "clan_changed" not in reasons:
            reasons.append(clan_reason)
        if wrong_region:
            action = "admin_check_region"
        elif review.member_id in unchecked and not absent:
            action = "admin_check_again"
        else:
            action = review_action(set(reasons), kind, linked, rename_blocked=rename_blocked)
        card.append("→ " + bot.t(action))
        yield "\n".join(card) + "\n"


def report_sections(bot, local, inspection=None, *, applying=False, importing=False, styled=False):
    def metric(key, value):
        line = f"{bot.t('metric_' + key)}: {value if value is not None else bot.t('status_never')}"
        return highlight(
            line, styled and key in ERROR_METRICS and isinstance(value, int) and value > 0
        )

    title = "admin_applied" if applying else "admin_preview" if importing else "admin_stats_title"
    lines = [bot.t("admin_local_note")]
    for key, value in local.items():
        if key in {"oldest", "newest"} and value is not None:
            value = datetime.fromtimestamp(value, UTC).isoformat()
        lines.append(metric(key, value))
    if inspection is not None:
        lines.extend(
            ["", bot.t("admin_coverage").format(done=inspection.processed, total=inspection.total)]
        )
        if not inspection.complete or inspection.partial:
            lines.append(highlight(bot.t("admin_partial"), styled))
        for key, value in inspection.metrics.items():
            if key == "linked_absent" and not inspection.discord_complete:
                value = bot.t("status_unknown")
            if (key == "visitor_roles" and not getattr(bot.config, "visitor_role_id", 0)) or (
                key == "contact_roles" and not getattr(bot.config, "clan_role_id", 0)
            ):
                value = bot.t("status_disabled")
            lines.append(metric(key, value))
        for review in inspection.reviews:
            if review.protected:
                lines.append(
                    bot.t("admin_nickname_unchanged").format(
                        name=report_name(review.name),
                        discord_id=review.member_id,
                        detail=bot.t("sync_" + review.protected),
                    )
                )
    yield bot.t(title), lines
    if inspection is not None:
        yield (
            bot.t("admin_errors_title"),
            list(error_cards(bot, inspection, styled=styled)) or [bot.t("admin_no_errors")],
        )


def report_lines(bot, local, inspection=None, *, applying=False):
    lines = []
    for title, section in report_sections(bot, local, inspection, applying=applying):
        if lines:
            lines.append("")
        lines.extend([title, *section])
    return lines


def report_file(bot, local, inspection=None, *, applying=False):
    lines = report_lines(bot, local, inspection, applying=applying)
    return discord.File(io.BytesIO(("\n".join(lines) + "\n").encode()), filename="wot-report.txt")


class ReportView(discord.ui.View):
    """Keep every figure readable without exceeding Discord's embed limits."""

    def __init__(self, bot, local, inspection=None, *, applying=False, importing=False):
        super().__init__(timeout=600)
        self.pages = []
        self.titles = []
        for title, blocks in report_sections(
            bot, local, inspection, applying=applying, importing=importing, styled=True
        ):
            self.titles.append(title)
            self.pages.append("")
            size = 0
            for block in blocks:
                length = len(block.encode("utf-16-le")) // 2 + 1
                if size + length > 4000:
                    self.titles.append(title)
                    self.pages.append("")
                    size = 0
                size += length
                self.pages[-1] += block + "\n"
        self.index = 0
        self.update_buttons()

    def update_buttons(self):
        self.previous.disabled = self.index == 0
        self.next.disabled = self.index == len(self.pages) - 1

    def embed(self):
        page = self.pages[self.index]
        color = (
            discord.Color.red()
            if any(line.startswith("🔴 **") for line in page.splitlines())
            else None
        )
        embed = discord.Embed(title=self.titles[self.index], description=page, color=color)
        embed.set_footer(text=f"{self.index + 1}/{len(self.pages)}")
        return embed

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        self.index = max(0, self.index - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next(self, interaction, button):
        self.index = min(len(self.pages) - 1, self.index + 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)


def register_admin_commands(bot):
    running = False
    last_started = float("-inf")

    async def run(interaction, *, importing=False, confirm=False):
        nonlocal running, last_started
        await interaction.response.defer(ephemeral=True)
        if running or time.monotonic() - last_started < OPERATION_COOLDOWN:
            await interaction.followup.send(bot.t("admin_busy"), ephemeral=True)
            return
        if interaction.guild is None or interaction.guild_id != bot.config.guild_id:
            raise ValueError("wrong_server")
        running, last_started = True, time.monotonic()
        try:
            log.info("Admin operation started: import=%s apply=%s", importing, confirm)
            now = int(time.time())
            local = local_statistics(bot.store, now)
            inspection = Inspection(bot)
            view = ReportView(bot, local, importing=importing)
            async with asyncio.timeout(DISCORD_TIMEOUT):
                message = await interaction.followup.send(
                    bot.t("admin_running"),
                    embed=view.embed(),
                    view=view,
                    ephemeral=True,
                    wait=True,
                )
            phase = "admin_phase_discord"

            async def progress():
                while True:
                    await asyncio.sleep(PROGRESS_INTERVAL)
                    text = bot.t("admin_progress").format(
                        phase=bot.t("admin_phase_discord" if inspection.enumerating else phase),
                        members=len(inspection.members),
                        done=inspection.processed,
                        total=inspection.total,
                        imported=inspection.metrics["imported"],
                    )
                    log.info(
                        "Admin progress: phase=%s members=%s checked=%s/%s imported=%s",
                        phase,
                        len(inspection.members),
                        inspection.processed,
                        inspection.total,
                        inspection.metrics["imported"],
                    )
                    try:
                        async with asyncio.timeout(DISCORD_TIMEOUT):
                            await message.edit(content=text)
                    except IO_ERRORS as exc:
                        log.warning("Admin progress delivery failed: %s", type(exc).__name__)

            heartbeat = asyncio.create_task(progress())
            failure = ""
            try:
                async with asyncio.timeout(OPERATION_TIMEOUT):
                    phase = "admin_phase_scan"
                    await inspection.scan(interaction.guild)
                    if importing and confirm:
                        phase = "admin_phase_apply"
                        await inspection.apply()
            except TimeoutError:
                inspection.partial = True
                log.warning(
                    "Admin operation timed out: checked=%s/%s imported=%s",
                    inspection.processed,
                    inspection.total,
                    inspection.metrics["imported"],
                )
            except Exception as exc:  # noqa: BLE001 - report failure without leaking exception text
                # Do not log exception text: external errors may contain credentials.
                inspection.partial = True
                log.error("Admin operation failed: phase=%s type=%s", phase, type(exc).__name__)
                failure = bot.t("admin_failed")
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            view.stop()
            applying = importing and confirm
            view = ReportView(bot, local, inspection, applying=applying, importing=importing)
            content = bot.t(
                "admin_import_note"
                if applying
                else "admin_read_only"
                if importing
                else "admin_stats_note"
            )
            if inspection.partial or not inspection.complete:
                content += "\n" + bot.t("admin_partial")
            if failure:
                content += "\n" + failure
            try:
                async with asyncio.timeout(DISCORD_TIMEOUT):
                    await message.edit(
                        content=content,
                        embed=view.embed(),
                        view=view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            except IO_ERRORS as exc:
                log.warning("Admin final delivery failed: %s", type(exc).__name__)
                # A failed edit must not silently discard the completed report.
                async with asyncio.timeout(DISCORD_TIMEOUT):
                    await interaction.followup.send(
                        content,
                        embed=view.embed(),
                        view=view,
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            log.info(
                "Admin operation finished: partial=%s checked=%s/%s imported=%s",
                inspection.partial,
                inspection.processed,
                inspection.total,
                inspection.metrics["imported"],
            )
        finally:
            running = False

    @bot.tree.command(description=bot.t("command_stats"))
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def stats(interaction: discord.Interaction):
        await run(interaction)

    @bot.tree.command(description=bot.t("command_admin_import_players"))
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def admin_import_players(interaction: discord.Interaction, confirm: bool = False):
        await run(interaction, importing=True, confirm=confirm)
