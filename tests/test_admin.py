import asyncio
from dataclasses import replace
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord import app_commands

from wot_verify import admin
from wot_verify.admin import Inspection, ReportView, Review, report_file, report_lines
from wot_verify.bot import VerifyBot
from wot_verify.config import Config
from wot_verify.i18n import CATALOGS
from wot_verify.statistics import local_statistics
from wot_verify.wargaming import UNKNOWN, AccountLookup, Wargaming


@pytest.fixture(params=["en", "fr"])
def env(tmp_path, monkeypatch, request):
    bot = VerifyBot(
        Config(
            discord_token="PRIVATE_TOKEN",
            wg_app_id="PRIVATE_APP",
            state_secret="x" * 32,
            guild_id=1,
            role_id=2,
            clan_role_id=3,
            visitor_role_id=4,
            public_url="https://example.org",
            database=str(tmp_path / "admin.sqlite3"),
            locale=request.param,
        )
    )
    members = {}
    accounts = {}
    memberships = {}

    async def fetch_members(limit=None):
        for member in list(members.values()):
            yield member

    roles = {
        identifier: SimpleNamespace(
            id=identifier,
            managed=False,
            permissions=discord.Permissions.none(),
            is_default=lambda identifier=identifier: identifier == 1,
        )
        for identifier in (1, 2, 3, 4)
    }
    guild = SimpleNamespace(
        id=1, fetch_members=fetch_members, get_role=roles.get, role_objects=roles
    )

    def add(discord_id=7, name="Player", roles=(2,), account_id=100, clan=(42, "commander", "TAG")):
        member = SimpleNamespace(
            id=discord_id,
            nick=name,
            display_name=name,
            bot=False,
            guild=guild,
            roles=[SimpleNamespace(id=r) for r in roles],
            edit=AsyncMock(),
            add_roles=AsyncMock(),
            remove_roles=AsyncMock(),
        )
        members[discord_id] = member
        base = name.split(" [")[0]
        accounts[base.casefold()] = (account_id, base)
        memberships[account_id] = clan
        return member

    async def find(name):
        return accounts.get(name.casefold())

    async def nickname(account_id):
        return next(name for identifier, name in accounts.values() if identifier == account_id)

    async def clan(account_id):
        return memberships.get(account_id)

    async def member(discord_id):
        if discord_id not in members:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not found"), "")
        return members[discord_id]

    bot.member = AsyncMock(side_effect=member)
    bot.sync_visitor_role = AsyncMock()
    bot.wg = SimpleNamespace(
        find_exact=AsyncMock(side_effect=find),
        nickname=AsyncMock(side_effect=nickname),
        creation_dates=AsyncMock(return_value={}),
        clan_membership=AsyncMock(side_effect=clan),
    )

    async def lookup(names, account_ids, *, clan_ids=()):
        result = AccountLookup()
        for name in dict.fromkeys(name.casefold() for name in names):
            try:
                result.searches[name] = await bot.wg.find_exact(name)
            except ValueError:
                result.searches[name] = UNKNOWN
        ids = set(account_ids)
        for account_id in ids:
            try:
                result.nicknames[account_id] = await bot.wg.nickname(account_id)
            except ValueError:
                pass
        ids.update(clan_ids)
        ids.update(match[0] for match in result.searches.values() if isinstance(match, tuple))
        for account_id in ids:
            try:
                result.clans[account_id] = await bot.wg.clan_membership(account_id)
            except ValueError:
                pass
        return result

    bot.wg.lookup = AsyncMock(side_effect=lookup)
    interaction = SimpleNamespace(
        guild_id=1,
        guild=guild,
        permissions=discord.Permissions(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock()))),
    )
    yield SimpleNamespace(
        bot=bot,
        members=members,
        add=add,
        accounts=accounts,
        clans=memberships,
        guild=guild,
        interaction=interaction,
    )
    bot.store.close()


async def test_preview_is_read_only_and_apply_imports_player_contact_visitor(env):
    member = env.add(name="Player [TAG]", roles=(2, 3, 4))
    before = list(env.bot.store.db.iterdump())
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert list(env.bot.store.db.iterdump()) == before
    assert inspection.metrics["importable"] == 1
    assert inspection.metrics["contacts_importable"] == 1
    env.bot.sync_visitor_role.assert_not_awaited()
    await inspection.apply()
    assert env.bot.store.get(7)["account_id"] == 100
    assert env.bot.store.get(7)["synced_at"] == 0
    assert env.bot.store.contact(7)["clan_id"] == 42
    assert env.bot.store.contact_tags(7) == [" [TAG]"]
    env.bot.sync_visitor_role.assert_awaited_once_with(member, player=True)
    member.edit.assert_not_awaited()
    member.add_roles.assert_not_awaited()
    member.remove_roles.assert_not_awaited()
    again = Inspection(env.bot)
    await again.scan(env.guild)
    await again.apply()
    assert again.metrics["imported"] == 0
    assert again.metrics["contacts_imported"] == 0


async def test_personnel_officer_contact_is_importable_and_keeps_valid_rank(env):
    env.add(name="Player [TAG]", roles=(2, 3), clan=(42, "personnel_officer", "TAG"))
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert inspection.metrics["rank_lost"] == 0
    assert inspection.metrics["contacts_importable"] == 1
    await inspection.apply()
    assert inspection.metrics["contacts_imported"] == 1
    assert env.bot.store.contact(7)["clan_id"] == 42


@pytest.mark.parametrize("kind", ["missing", "wrong_tag", "api_failure"])
async def test_desynchronized_and_unknown_identities_are_not_imported(env, kind):
    env.add(name="Player [TAG]", roles=(2, 3, 4))
    if kind == "missing":
        env.accounts.clear()
    elif kind == "wrong_tag":
        env.clans[100] = (42, "commander", "NEW")
    else:
        env.bot.wg.find_exact.side_effect = ValueError("wg_error")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7) is None
    assert inspection.metrics["wg_unknown" if kind == "api_failure" else "desynchronized"] == 1
    if kind == "api_failure":
        assert inspection.metrics["desynchronized"] == 0
    env.bot.sync_visitor_role.assert_not_awaited()


@pytest.mark.parametrize("kind", ["account_taken", "duplicate_account", "existing_other_link"])
async def test_identity_conflicts_never_replace_links(env, kind):
    env.add()
    if kind == "account_taken":
        env.bot.store.link(99, "eu", 100, "Player")
    elif kind == "duplicate_account":
        env.add(discord_id=8)
    else:
        env.bot.store.link(7, "eu", 101, "Other")
        env.accounts["other"] = (101, "Other")
    before = list(env.bot.store.db.iterdump())
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert list(env.bot.store.db.iterdump()) == before
    env.bot.sync_visitor_role.assert_not_awaited()


@pytest.mark.parametrize("kind", ["clan_taken", "duplicate_clan", "bad_rank", "missing_tag"])
async def test_contact_conflict_allows_independent_player_import(env, kind):
    env.add(name="Player" if kind == "missing_tag" else "Player [TAG]", roles=(2, 3))
    if kind == "clan_taken":
        env.bot.store.reserve_contact(99, "eu", 42)
    elif kind == "duplicate_clan":
        env.add(discord_id=8, name="Other [TAG]", roles=(2, 3), account_id=101)
    elif kind == "bad_rank":
        env.clans[100] = (42, "private", "TAG")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7)["account_id"] == 100
    assert env.bot.store.contact(7) is None
    if kind == "duplicate_clan":
        assert env.bot.store.contact(8) is None
        assert env.bot.store.get(8) is not None


async def test_ineligible_unlinked_contact_requires_moderation_without_reservation(env):
    env.add(name="Player [TAG]", roles=(2, 3), clan=(42, "private", "TAG"))
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert env.bot.store.get(7) is None
    assert env.bot.store.contact(7) is None
    card = report_lines(env.bot, {}, inspection)[-1]
    assert env.bot.t("metric_rank_lost") in card
    assert env.bot.t("metric_role_without_reservation") in card
    assert env.bot.t("admin_check_reservation") in card
    assert "/contacts" not in card


@pytest.mark.parametrize("unsafe", [False, True])
async def test_contact_review_takes_priority_over_visitor_retry_after_import(env, unsafe):
    rank = "commander" if unsafe else "private"
    env.add(name="Player [TAG]", roles=(2, 3, 4), clan=(42, rank, "TAG"))
    env.guild.role_objects[3].managed = unsafe
    env.bot.sync_visitor_role.side_effect = ValueError("discord_error")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7) is not None
    assert env.bot.store.contact(7) is None
    card = report_lines(env.bot, {}, inspection, applying=True)[-1]
    assert env.bot.t("metric_visitor_failed") in card
    expected_reason = "metric_unsafe_role" if unsafe else "metric_role_without_reservation"
    expected_action = "admin_check_logs" if unsafe else "admin_check_reservation"
    assert env.bot.t(expected_reason) in card
    assert env.bot.t(expected_action) in card
    assert "/resync" not in card


async def test_imported_owner_missing_contact_tag_still_requires_reservation_review(env):
    member = env.add(name="Player", roles=(2, 3))
    env.guild.owner_id = member.id
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(member.id)["account_id"] == 100
    assert env.bot.store.contact(member.id) is None
    assert inspection.metrics["role_without_reservation"] == 1
    assert inspection.metrics["tag_mismatch"] == 0
    card = ReportView(env.bot, {}, inspection, applying=True).pages[-1]
    assert env.bot.t("metric_role_without_reservation") in card
    assert env.bot.t("admin_check_reservation") in card
    assert env.bot.t("admin_no_errors") not in card
    member.edit.assert_not_awaited()


@pytest.mark.parametrize("visitor", [False, True])
async def test_imported_owner_keeps_display_name_and_real_visitor_error(env, visitor):
    member = env.add(name="player", roles=(2, 4) if visitor else (2,))
    env.guild.owner_id = member.id
    env.accounts["player"] = (100, "Player")
    env.bot.sync_visitor_role.side_effect = ValueError("discord_error")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert env.bot.t("admin_check_identity") in report_lines(env.bot, {}, inspection)[-1]
    await inspection.apply()
    assert env.bot.store.get(member.id)["nickname"] == "Player"
    lines = report_lines(env.bot, {}, inspection, applying=True)
    assert any(env.bot.t("sync_owner") in line for line in lines)
    assert inspection.metrics["nickname_mismatch"] == 0
    action = "admin_check_visitor" if visitor else "admin_no_errors"
    assert lines[-1].strip().endswith(env.bot.t(action))
    member.edit.assert_not_awaited()


async def test_visitor_failure_keeps_imported_link(env):
    env.add(roles=(2, 4))
    env.bot.sync_visitor_role.side_effect = ValueError("discord_error")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7) is not None
    assert inspection.metrics["visitor_failed"] == 1
    card = report_lines(env.bot, {}, inspection, applying=True)[-1]
    assert env.bot.t("admin_check_visitor") in card
    assert "/diagnose" in card and "/resync" in card
    assert env.bot.t("admin_check_identity") not in card


@pytest.mark.parametrize("kind", ["name", "roles", "link", "clan"])
async def test_changes_after_preview_are_skipped(env, kind):
    member = env.add(name="Player [TAG]", roles=(2, 3, 4))
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    if kind == "name":
        member.nick = "Other"
    elif kind == "roles":
        member.roles = []
    elif kind == "link":
        env.bot.store.link(7, "eu", 102, "Other")
    else:
        env.clans[100] = (43, "commander", "NEW")
    await inspection.apply()
    assert inspection.metrics["imported"] == 0
    assert inspection.metrics["changed_during_scan"] == 1
    env.bot.sync_visitor_role.assert_not_awaited()


async def test_incomplete_discord_enumeration_does_not_claim_absence_or_apply(env):
    member = env.add(roles=(2, 4))
    env.bot.store.link(99, "eu", 200, "Absent")

    async def partial(limit=None):
        yield member
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "")

    env.guild.fetch_members = partial
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert not inspection.complete
    assert inspection.metrics["linked_absent"] == 0
    assert env.bot.store.get(7) is None
    file = report_file(env.bot, {}, inspection)
    assert env.bot.t("status_unknown") in file.fp.getvalue().decode()


async def test_live_metrics_and_missing_contact_grade_are_checked(env):
    env.add(name="Old", roles=(4,))
    env.accounts["player"] = (100, "Player")
    del env.accounts["old"]
    env.clans[100] = (43, "private", "NEW")
    env.bot.store.link(7, "eu", 100, "Player")
    env.bot.store.reserve_contact(7, "eu", 42)
    env.bot.store.link(99, "eu", 200, "Absent")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert inspection.metrics["linked_absent"] == 1
    assert inspection.metrics["linked_without_player"] == 1
    assert inspection.metrics["reservation_without_role"] == 1
    assert inspection.metrics["clan_changed"] == 1
    assert inspection.metrics["rank_lost"] == 1
    assert inspection.metrics["nickname_mismatch"] == 1


@pytest.mark.parametrize("name", ["stats", "admin_import_players"])
async def test_commands_private_runtime_permissions_and_report_translation(env, name):
    env.add()
    command = env.bot.tree.get_command(name)
    assert command.default_permissions.administrator
    env.interaction.permissions = discord.Permissions.none()
    with pytest.raises(app_commands.MissingPermissions):
        await command.checks[0](env.interaction)
    env.interaction.permissions = discord.Permissions(administrator=True)
    assert command.checks[0](env.interaction)
    before = list(env.bot.store.db.iterdump())
    await command.callback(env.interaction)
    env.interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert env.interaction.followup.send.call_args.kwargs["ephemeral"]
    message = env.interaction.followup.send.return_value
    final = message.edit.call_args.kwargs
    text = "\n".join(final["view"].pages)
    title = "admin_stats_title" if name == "stats" else "admin_preview"
    assert final["embed"].title == env.bot.t(title)
    note = "admin_stats_note" if name == "stats" else "admin_read_only"
    assert env.bot.t(note) in final["content"]
    assert "attachments" not in final
    assert "file" not in env.interaction.followup.send.call_args.kwargs
    assert len(final["embed"]) <= 6000
    assert "PRIVATE_" not in text
    assert "<@" not in text
    assert env.bot.t("metric_importable") in text
    assert list(env.bot.store.db.iterdump()) == before
    assert all(
        "metric_" + key in CATALOGS[env.bot.config.locale] for key in Inspection(env.bot).metrics
    )
    assert all(
        "metric_" + key in CATALOGS[env.bot.config.locale]
        for key in local_statistics(env.bot.store, 4_000_000)
    )
    await env.bot.tree.get_command("stats").callback(env.interaction)
    assert env.interaction.followup.send.call_args.args == (env.bot.t("admin_busy"),)


async def test_command_confirmation_applies_import(env):
    env.add()
    await env.bot.tree.get_command("admin_import_players").callback(env.interaction, confirm=True)
    assert env.bot.store.get(7) is not None


async def test_wrong_server_and_timeout_release_operation(env, monkeypatch):
    from wot_verify import admin

    env.interaction.guild_id = 999
    with pytest.raises(ValueError, match="wrong_server"):
        await env.bot.tree.get_command("stats").callback(env.interaction)
    env.interaction.guild_id = 1
    monkeypatch.setattr(admin, "OPERATION_TIMEOUT", 0)
    await env.bot.tree.get_command("stats").callback(env.interaction)
    final = env.interaction.followup.send.return_value.edit.call_args.kwargs
    assert env.bot.t("admin_partial") in "\n".join(final["view"].pages)


async def test_stats_timeout_before_wg_check_does_not_suggest_resync(env):
    member = env.add(name="Player")
    member.nick = "Old"
    env.guild.owner_id = member.id
    store = env.bot.store
    store.link(7, "eu", 100, "Player")
    store.sync_failure_notice(7, 100000, "wg_nickname")
    before = list(store.db.iterdump())
    env.bot.wg.lookup.side_effect = TimeoutError
    await env.bot.tree.get_command("stats").callback(env.interaction)
    final = env.interaction.followup.send.return_value.edit.call_args.kwargs
    assert env.bot.t("admin_partial") in final["content"]
    card = final["view"].pages[-1]
    assert "Old" in card and env.bot.t("sync_wg_nickname") in card
    assert env.bot.t("admin_check_again") in card
    assert "/resync" not in card
    assert list(store.db.iterdump()) == before


@pytest.mark.parametrize("region", ["com", "asia"])
@pytest.mark.parametrize("absent_contact", [False, True])
async def test_import_rejects_foreign_region_identity(env, region, absent_contact):
    store = env.bot.store
    store.link(7, region, 100, "Player")
    if absent_contact:
        store.reserve_contact(7, region, 42)
    else:
        env.add(roles=(2, 4))
    before = list(store.db.iterdump())
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, {}, inspection)[-1]
    assert region.upper() in card and "EU" in card
    assert env.bot.t("admin_check_region") in card
    assert "/stats" not in card and "/resync" not in card
    await inspection.apply()
    assert report_lines(env.bot, {}, inspection, applying=True)[-1] == card
    assert inspection.metrics["wg_unknown"] == 1
    assert inspection.metrics["imported"] == 0
    env.bot.wg.lookup.assert_awaited_once_with([], [], clan_ids=[])
    env.bot.wg.find_exact.assert_not_awaited()
    env.bot.wg.nickname.assert_not_awaited()
    env.bot.wg.clan_membership.assert_not_awaited()
    env.bot.sync_visitor_role.assert_not_awaited()
    assert list(store.db.iterdump()) == before


async def test_import_rechecks_unique_constraints_after_scan(env):
    env.add(roles=(2, 4))
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    env.bot.store.link(99, "eu", 100, "Player")
    await inspection.apply()
    assert env.bot.store.get(7) is None
    assert inspection.metrics["import_failed"] == 1
    env.bot.sync_visitor_role.assert_not_awaited()


def test_import_transaction_rolls_back_link_on_clan_conflict(env):
    env.bot.store.reserve_contact(99, "eu", 42)
    with pytest.raises(ValueError):
        env.bot.store.import_player(7, "eu", 100, "Player", clan_id=42, tag="TAG")
    assert env.bot.store.get(7) is None


async def test_contact_without_player_is_never_imported(env):
    member = env.add(name="Player [TAG]", roles=(3,))
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert inspection.metrics["contact_without_player"] == 1
    assert env.bot.store.get(member.id) is None
    card = report_lines(env.bot, {}, inspection, applying=True)[-1]
    assert "Player" in card
    assert env.bot.t("metric_contact_without_player") in card
    assert env.bot.t("metric_role_without_reservation") in card
    assert env.bot.t("admin_check_reservation") in card


def test_local_statistics_preserve_callers_pending_transaction(env):
    env.bot.store.db.execute("INSERT INTO links VALUES (7, 'eu', 100, 'Player', 0)")
    local_statistics(env.bot.store, 4_000_000)
    env.bot.store.db.rollback()
    assert env.bot.store.get(7) is None


async def test_running_guard_blocks_other_admin_operations(env):
    started = asyncio.Event()
    release = asyncio.Event()
    original = env.guild.fetch_members

    async def blocked(limit=None):
        started.set()
        await release.wait()
        async for member in original(limit=limit):
            yield member

    env.guild.fetch_members = blocked
    task = asyncio.create_task(env.bot.tree.get_command("stats").callback(env.interaction))
    await started.wait()
    try:
        await env.bot.tree.get_command("admin_import_players").callback(
            env.interaction, confirm=True
        )
        assert env.interaction.followup.send.call_args.args == (env.bot.t("admin_busy"),)
    finally:
        release.set()
        await task


async def test_operation_failure_releases_guard_after_cooldown(env, monkeypatch):
    from wot_verify import admin

    env.interaction.followup.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), ""
    )
    with pytest.raises(discord.Forbidden):
        await env.bot.tree.get_command("stats").callback(env.interaction)
    env.interaction.followup.send.side_effect = None
    monkeypatch.setattr(admin, "OPERATION_COOLDOWN", 0)
    await env.bot.tree.get_command("stats").callback(env.interaction)
    assert env.interaction.followup.send.call_args.kwargs["wait"]


async def test_unknown_recheck_is_reported_without_import(env):
    env.add()
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    env.bot.wg.find_exact.side_effect = ValueError("wg_error")
    await inspection.apply()
    assert env.bot.store.get(7) is None
    assert inspection.metrics["changed_during_scan"] == 0
    assert inspection.metrics["wg_unknown"] == 1
    assert inspection.metrics["import_failed"] == 1


async def test_timeout_during_application_preserves_completed_results(env, monkeypatch):
    from wot_verify import admin

    env.add()
    env.add(discord_id=8, name="Other", account_id=101)
    original = Inspection.apply

    async def interrupted(self):
        # Apply just one reviewed identity, then simulate the operation deadline.
        self.reviews = self.reviews[:1]
        await original(self)
        raise TimeoutError

    monkeypatch.setattr(admin.Inspection, "apply", interrupted)
    await env.bot.tree.get_command("admin_import_players").callback(env.interaction, confirm=True)
    assert env.bot.store.db.execute("SELECT count(*) FROM links").fetchone()[0] == 1
    final = env.interaction.followup.send.return_value.edit.call_args.kwargs
    assert env.bot.t("admin_partial") in "\n".join(final["view"].pages)


async def test_discord_change_at_final_fetch_is_skipped(env):
    env.add(roles=(2, 4))
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    member = env.members[7]
    calls = 0

    async def fetch(discord_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            member.roles = []
        return member

    env.bot.member.side_effect = fetch
    await inspection.apply()
    assert env.bot.store.get(7) is None
    assert inspection.metrics["changed_during_scan"] == 1
    env.bot.sync_visitor_role.assert_not_awaited()


async def test_nickname_falls_back_to_display_name(env):
    member = env.add()
    member.nick = None
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7)["account_id"] == 100


async def test_api_starts_are_spaced_and_concurrency_bounded(tmp_path):
    # Use the real rate limiter, independently from the fixture's fast API double.
    bot = VerifyBot(
        Config(
            discord_token="token",
            wg_app_id="app",
            state_secret="x" * 32,
            guild_id=1,
            role_id=2,
            public_url="https://example.org",
            database=str(tmp_path / "rate.sqlite3"),
        )
    )
    try:
        wg = Wargaming(None, "app", "eu")
        starts = []
        active = 0
        maximum = 0

        async def request(*args, **kwargs):
            nonlocal active, maximum
            starts.append(asyncio.get_running_loop().time())
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.7)
            active -= 1

        wg._request_once = request
        await asyncio.gather(*(wg.request("account/info") for _ in range(3)))
        assert maximum <= 2
        assert all(right - left >= 0.48 for left, right in pairwise(starts))
    finally:
        bot.store.close()


async def test_absence_does_not_resolve_clan_review_during_wg_outage(env):
    store = env.bot.store
    store.link(99, "eu", 200, "Departed")
    store.reserve_contact(99, "eu", 42)
    store.record_clan_review(99, "rank_lost")
    with pytest.raises(discord.NotFound):
        await env.bot.sync(store.get(99))
    env.bot.wg.clan_membership.side_effect = ValueError("wg_error")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, {}, inspection)[-1]
    assert env.bot.t("metric_rank_lost") in card
    assert env.bot.t("metric_wg_unknown") in card
    assert local_statistics(store, 4_000_000)["sync_clan"] == 1
    assert store.contact(99)["clan_id"] == 42
    env.add(99, "Departed", account_id=200)
    await env.bot.sync(store.get(99))
    assert local_statistics(store, 4_000_000)["sync_clan"] == 1
    store.unlink(99)
    assert local_statistics(store, 4_000_000)["sync_clan"] == 0


async def test_absent_contact_clan_and_rank_are_still_checked_without_role_mutation(env):
    env.bot.store.link(99, "eu", 200, "Departed")
    env.bot.store.reserve_contact(99, "eu", 42)
    env.clans[200] = (43, "private", "NEW")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert inspection.metrics["linked_absent"] == 1
    assert inspection.metrics["clan_changed"] == 1
    assert inspection.metrics["rank_lost"] == 1
    assert inspection.processed == inspection.total == 1
    assert env.bot.store.contact(99)["clan_id"] == 42
    env.bot.member.assert_not_awaited()
    env.bot.sync_visitor_role.assert_not_awaited()


async def test_invalid_identity_does_not_block_valid_candidate_for_free_clan(env):
    env.add(name="Player [TAG]", roles=(2, 3))
    env.bot.store.link(99, "eu", 100, "Player")
    env.add(discord_id=8, name="Other [TAG]", roles=(2, 3), account_id=101)
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7) is None
    assert env.bot.store.get(8)["account_id"] == 101
    assert env.bot.store.contact(8)["clan_id"] == 42
    assert inspection.metrics["identity_conflict"] == 1
    assert inspection.metrics["contacts_imported"] == 1


@pytest.mark.parametrize("failure", ["search", "clan"])
async def test_ambiguous_names_remain_blocked_when_one_api_check_fails(env, failure, monkeypatch):
    # Split duplicates across API batches: an unknown twin must still block import.
    monkeypatch.setattr(admin, "BATCH_SIZE", 1)
    env.add(name="Player [TAG]", roles=(2, 3))
    env.add(discord_id=8, name="player", roles=(2,))
    calls = {"search": 0, "clan": 0}

    async def find(name):
        calls["search"] += 1
        if failure == "search" and calls["search"] == 1:
            raise ValueError("wg_error")
        return 100, "Player"

    async def clan(account_id):
        calls["clan"] += 1
        if failure == "clan" and calls["clan"] == 1:
            raise ValueError("wg_error")
        return 42, "commander", "TAG"

    env.bot.wg.find_exact.side_effect = find
    env.bot.wg.clan_membership.side_effect = clan
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7) is None
    assert env.bot.store.get(8) is None
    assert inspection.metrics["wg_unknown"] == 1
    assert inspection.metrics["identity_conflict"] == 1
    env.bot.sync_visitor_role.assert_not_awaited()


@pytest.mark.parametrize("kind", ["default", "admin", "managed", "missing"])
async def test_import_reuses_player_role_safety_checks(env, kind):
    if kind == "default":
        env.bot.config = replace(env.bot.config, role_id=1)
        env.add(roles=(1, 4))
    else:
        env.add(roles=(2, 4))
        if kind == "admin":
            env.guild.role_objects[2].permissions.administrator = True
        elif kind == "managed":
            env.guild.role_objects[2].managed = True
        else:
            del env.guild.role_objects[2]
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7) is None
    assert inspection.metrics["unsafe_role"] == 1
    env.bot.sync_visitor_role.assert_not_awaited()


@pytest.mark.parametrize("kind", ["admin", "managed", "missing"])
async def test_unsafe_contact_role_does_not_create_reservation(env, kind):
    env.add(name="Player [TAG]", roles=(2, 3))
    if kind == "admin":
        env.guild.role_objects[3].permissions.administrator = True
    elif kind == "managed":
        env.guild.role_objects[3].managed = True
    else:
        del env.guild.role_objects[3]
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7)["account_id"] == 100
    assert env.bot.store.contact(7) is None
    assert inspection.metrics["unsafe_role"] == 1


async def test_existing_owner_keeps_priority_over_unknown_duplicate(env):
    owner = env.add(roles=(2, 4))
    env.bot.store.link(7, "eu", 100, "Player")
    env.add(discord_id=8)
    env.bot.wg.find_exact.side_effect = ValueError("wg_error")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.get(7)["account_id"] == 100
    assert env.bot.store.get(8) is None
    env.bot.sync_visitor_role.assert_awaited_once_with(owner, player=True)


@pytest.mark.parametrize("role_id", [2, 3])
async def test_role_safety_is_rechecked_at_final_member_fetch(env, role_id):
    member = env.add(name="Player [TAG]", roles=(2, 3, 4))
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    calls = 0

    async def fetch(discord_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            env.guild.role_objects[role_id].permissions.administrator = True
        return member

    env.bot.member.side_effect = fetch
    await inspection.apply()
    assert env.bot.store.contact(7) is None
    if role_id == 2:
        assert env.bot.store.get(7) is None
        env.bot.sync_visitor_role.assert_not_awaited()
    else:
        assert env.bot.store.get(7)["account_id"] == 100
        env.bot.sync_visitor_role.assert_awaited_once_with(member, player=True)
    assert inspection.metrics["unsafe_role"] == 1


async def test_repeated_partial_imports_make_progress_past_completed_players(env, monkeypatch):
    env.add(discord_id=7, name="Done", account_id=100)
    env.bot.store.link(7, "eu", 100, "Done")
    env.add(discord_id=8, name="Pending", account_id=101)
    env.add(discord_id=9, name="Last", account_id=102)

    original = Inspection.apply_review
    # The remaining budget permits applying one reviewed identity per invocation.
    for expected_id in (8, 9):
        inspection = Inspection(env.bot)
        await inspection.scan(env.guild)
        calls = 0

        async def deadline(self, review, fresh, wg):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise asyncio.CancelledError
            return await original(self, review, fresh, wg)

        monkeypatch.setattr(Inspection, "apply_review", deadline)
        try:
            await inspection.apply()
        except asyncio.CancelledError:
            pass
        assert env.bot.store.get(expected_id) is not None
        assert inspection.metrics["imported"] == 1


async def test_already_linked_contact_still_imports_missing_tag_tracking(env):
    env.add(name="Player [TAG]", roles=(2, 3))
    env.bot.store.link(7, "eu", 100, "Player")
    env.bot.store.reserve_contact(7, "eu", 42)
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    await inspection.apply()
    assert env.bot.store.contact_tags(7) == [" [TAG]"]


async def test_progress_is_visible_while_wg_waits(env, monkeypatch):
    env.add()
    entered, release, updated = asyncio.Event(), asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(admin, "PROGRESS_INTERVAL", 0.01)

    async def find(name):
        entered.set()
        await release.wait()
        return (100, name)

    async def edit(**kwargs):
        if "Comptes contrôlés" in kwargs["content"] or "Accounts checked" in kwargs["content"]:
            updated.set()

    env.bot.wg.find_exact.side_effect = find
    env.interaction.followup.send.return_value.edit.side_effect = edit
    task = asyncio.create_task(env.bot.tree.get_command("stats").callback(env.interaction))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(updated.wait(), 1)
    finally:
        release.set()
        await task


async def test_final_edit_failure_sends_new_private_report(env, caplog):
    env.add()
    env.interaction.followup.send.return_value.edit.side_effect = discord.HTTPException(
        SimpleNamespace(status=400, reason="Bad Request"), "PRIVATE_TOKEN"
    )
    await env.bot.tree.get_command("stats").callback(env.interaction)
    assert env.interaction.followup.send.await_count == 2
    final = env.interaction.followup.send.call_args.kwargs
    assert final["ephemeral"]
    assert env.bot.t("metric_importable") in "\n".join(final["view"].pages)
    assert "PRIVATE_TOKEN" not in caplog.text
    assert "Admin final delivery failed" in caplog.text


async def test_unexpected_scan_failure_is_visible_and_logged(env, monkeypatch, caplog):
    monkeypatch.setattr(Inspection, "scan", AsyncMock(side_effect=RuntimeError("PRIVATE_TOKEN")))
    await env.bot.tree.get_command("stats").callback(env.interaction)
    content = env.interaction.followup.send.return_value.edit.call_args.kwargs["content"]
    assert env.bot.t("admin_failed") in content
    assert env.bot.t("admin_partial") in content
    assert "PRIVATE_TOKEN" not in caplog.text
    assert "Admin operation failed" in caplog.text


async def test_large_report_is_paginated_and_every_figure_is_kept(env):
    local = {str(i): 2**63 for i in range(500)}
    view = ReportView(env.bot, local)
    assert len(view.pages) > 1
    assert sum(page.count(str(2**63)) for page in view.pages) == 500
    for index in range(len(view.pages)):
        view.index = index
        assert len(view.embed().description) <= 4096
        assert len(view.embed()) <= 6000
    interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
    view.index = 0
    await view.next.callback(interaction)
    assert view.index == 1
    await view.previous.callback(interaction)
    assert view.index == 0
    assert view.previous.disabled


async def test_timeout_never_reports_success_only(env, monkeypatch, caplog):
    env.add()
    monkeypatch.setattr(admin, "OPERATION_TIMEOUT", 0)
    await env.bot.tree.get_command("admin_import_players").callback(env.interaction, confirm=True)
    content = env.interaction.followup.send.return_value.edit.call_args.kwargs["content"]
    assert env.bot.t("admin_partial") in content
    assert env.bot.store.get(7) is None
    assert "Admin operation timed out" in caplog.text


async def test_4141_members_and_638_players_keep_wg_and_birthday_requests_batched(env):
    # Real WG batching, parsing and rate limiter; fake transport and Discord only.
    for i in range(4141):
        env.members[i + 100] = SimpleNamespace(
            id=i + 100,
            nick=f"Player_{i}",
            display_name=f"Player_{i}",
            bot=False,
            guild=env.guild,
            roles=[SimpleNamespace(id=2 if i < 638 else 1)],
        )
    wg = Wargaming(None, "app", "eu")

    async def request(endpoint, **params):
        if endpoint == "account/list":
            return [
                {
                    "account_id": int(name.split("_")[1]) + 10000,
                    "nickname": f"Player_{int(name.split('_')[1])}",
                }
                for name in params["search"].split(",")
            ]
        if endpoint == "account/info":
            assert params["fields"] == "created_at"
            return {
                account_id: {"created_at": 1352203200}
                for account_id in params["account_id"].split(",")
            }
        assert endpoint == "clans/accountinfo"
        return {account_id: None for account_id in params["account_id"].split(",")}

    wg._request_once = AsyncMock(side_effect=request)
    env.bot.wg = wg
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert inspection.complete
    assert inspection.processed == inspection.total == 638
    assert inspection.metrics["members_checked"] == 4141
    assert inspection.metrics["importable"] == 638
    assert wg._request_once.await_count == 14
    assert env.bot.store.get(100) is None
    await inspection.apply()
    assert inspection.metrics["imported"] == 638
    # 14 requests per identity review, plus seven date batches on confirmed import.
    assert wg._request_once.await_count == 35
    date_calls = [c for c in wg._request_once.await_args_list if c.args == ("account/info",)]
    assert [len(c.kwargs["account_id"].split(",")) for c in date_calls] == [100] * 6 + [38]
    assert env.bot.birthdays.store.created_at("eu", 10000) == 1352203200
    assert env.bot.store.get(100)["account_id"] == 10000
    assert env.bot.store.get(737)["account_id"] == 10637
    assert env.bot.store.get(738) is None


def test_report_lists_error_names_and_omits_matches_and_success_events(env):
    inspection = Inspection(env.bot)
    inspection.complete = inspection.discord_complete = True
    errors = ("clan_changed", "rank_lost", "tag_mismatch", "nickname_mismatch")
    for i, reason in enumerate(errors):
        inspection.metrics[reason] = 1
        inspection.reviews.append(
            Review(
                i + 7,
                f"DiscordPlayer{i}",
                {2},
                account_id=i + 100,
                nickname=f"WotPlayer{i}",
                reasons=[reason, reason, "imported"],
            )
        )
    inspection.metrics["imported"] = 5
    inspection.reviews.extend(
        [
            Review(90, "MatchingPlayer", {2}, account_id=900, nickname="MatchingPlayer"),
            Review(
                91,
                "ImportedPlayer",
                {2},
                account_id=901,
                nickname="ImportedPlayer",
                reasons=["imported", "contacts_imported", "visitor_removed"],
            ),
            Review(92, "AbsentOnly", set(), account_id=902, reasons=["linked_absent"]),
        ]
    )
    before = list(env.bot.store.db.iterdump())
    lines = report_lines(env.bot, {}, inspection, applying=True)
    start = lines.index(env.bot.t("admin_errors_title")) + 1
    details = lines[start:]
    assert len(details) == len(errors)
    for i, (reason, line) in enumerate(zip(errors, details, strict=True)):
        assert f"DiscordPlayer{i}" in line
        assert f"WotPlayer{i}" in line
        assert f"ID {i + 7}" in line and f"ID {i + 100}" in line
        assert line.count(env.bot.t("metric_" + reason)) == 1
        assert env.bot.t("metric_imported") not in line
    assert env.bot.t("metric_imported") + ": 5" in lines
    assert not any("MatchingPlayer" in line or "ImportedPlayer" in line for line in lines)
    assert list(env.bot.store.db.iterdump()) == before
    env.bot.wg.lookup.assert_not_awaited()


async def test_report_groups_stored_outcomes_and_current_anomalies(env):
    store = env.bot.store
    for i, name in enumerate(("Owner", "Contact", "Player", "Legacy"), 1):
        member = env.add(i, name, roles=(2, 3) if i == 2 else (2,), account_id=100 + i)
        store.link(i, "eu", 100 + i, name)
        if i == 1:
            member.nick = "Old"
            env.guild.owner_id = member.id
        if i == 2:
            member.nick = "Contact [TAG]"
            env.clans[102] = (42, "private", "TAG")
            store.reserve_contact(2, "eu", 42)
    store.record_clan_review(2, "rank_lost")
    store.sync_failure_notice(3, 10, "visitor_role")
    with store.db:
        store.db.execute("INSERT INTO audit_failures VALUES (4, 86, 0)")
    before = list(store.db.iterdump())
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    local = local_statistics(store, 4_000_000)
    assert local["sync_clan"] == local["sync_technical"] == 1
    assert local["failures"] == 2 and local["due"] == 4
    view = ReportView(env.bot, local, inspection)
    view.index = len(view.pages) - 1
    assert view.embed().title == env.bot.t("admin_errors_title")
    contact, legacy, player = view.embed().description.strip().split("\n\n")
    assert env.bot.t("admin_check_contact") in contact
    assert contact.count(env.bot.t("metric_rank_lost")) == 1
    assert env.bot.t("admin_sync_legacy").format(count=86) in legacy
    assert "🔴 **" + env.bot.t("admin_sync_legacy").format(count=86) + "**" in legacy
    assert (
        "🔴 **" + env.bot.t("admin_sync_clan").format(detail=env.bot.t("metric_rank_lost")) + "**"
        in contact
    )
    assert "🔴 **" + env.bot.t("metric_sync_technical") + ": 1**" in view.pages[0]
    assert env.bot.t("sync_owner") in view.pages[0]
    assert inspection.metrics["nickname_mismatch"] == inspection.metrics["desynchronized"] == 0
    assert view.embed().color == discord.Color.red()
    assert env.bot.t("sync_visitor_role") in player and env.bot.t("admin_check_logs") in player
    assert list(store.db.iterdump()) == before


async def test_stats_highlights_only_anomalies_in_summary_and_player_cards(env):
    member = env.add(name="Player")
    member.nick = "Old"
    store = env.bot.store
    store.link(7, "eu", 100, "Player")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    local = local_statistics(store, 4_000_000)
    view = ReportView(env.bot, local, inspection)
    summary, details = view.pages
    assert view.embed().color == discord.Color.red()
    for key in ("nickname_mismatch", "desynchronized"):
        label = env.bot.t("metric_" + key)
        assert f"🔴 **{label}: 1**" in summary.splitlines()
        assert f"🔴 **• {label}**" in details.splitlines()
    for key, value in (("links", 1), ("due", 1), ("rank_lost", 0), ("sync_technical", 0)):
        assert f"{env.bot.t('metric_' + key)}: {value}" in summary.splitlines()
    assert "→ " + env.bot.t("admin_check_resync") in details
    assert "🔴" not in "\n".join(report_lines(env.bot, local, inspection))
    member.edit.assert_not_awaited()


async def test_owner_with_wg_failure_still_shows_technical_error(env):
    env.guild.owner_id = env.add().id
    store = env.bot.store
    store.link(7, "eu", 100, "Player")
    store.sync_failure_notice(7, 100000, "wg_nickname")
    env.bot.wg.nickname.side_effect = ValueError("wg_error")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, {}, inspection)[-1]
    assert env.bot.t("sync_wg_nickname") in card
    assert env.bot.t("metric_wg_unknown") in card


async def test_clan_review_survives_technical_failure_and_preserves_alert_cooldown(env):
    env.add(name="Player [TAG]", roles=(2, 3))
    store = env.bot.store
    store.link(7, "eu", 100, "Player")
    store.reserve_contact(7, "eu", 42)
    now = 4_000_000
    assert not store.sync_failure_notice(7, now, "wg_clan")
    assert store.sync_failure_notice(7, now, "wg_clan")
    assert store.record_clan_review(7, "rank_lost")
    assert local_statistics(store, now)["failures"] == 0
    assert not store.sync_failure_notice(7, now + 1, "wg_clan")
    assert not store.sync_failure_notice(7, now + 2, "wg_clan")
    local = local_statistics(store, now + 2)
    assert local["sync_technical"] == local["sync_clan"] == local["alerts_24h"] == 1
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, local, inspection)[-1]
    assert env.bot.t("metric_rank_lost") in card
    assert env.bot.t("sync_wg_clan") in card
    assert store.sync_failure_notice(7, now + 86400, "wg_clan")
    assert not store.record_clan_review(7, "rank_lost")
    assert store.record_clan_review(7, "clan_changed")
    store.release_contact(7)
    assert local_statistics(store, now + 86400)["sync_clan"] == 0
    assert report_lines(env.bot, {}, Inspection(env.bot))[-1] == env.bot.t("admin_no_errors")


@pytest.mark.parametrize("clan", [(42, "private", "TAG"), (43, "commander", "NEW"), None])
async def test_current_clan_problem_takes_priority_over_saved_length_issue(env, clan):
    env.add(name="Player [TAG]", roles=(2, 3), clan=clan)
    store = env.bot.store
    store.link(7, "eu", 100, "Player")
    store.reserve_contact(7, "eu", 42)
    store.record_clan_review(7, "clan_name_long")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, {}, inspection)[-1]
    saved = env.bot.t("admin_sync_clan").format(detail=env.bot.t("sync_clan_name_long"))
    assert saved in card.splitlines()
    assert env.bot.t("admin_check_contact") in card
    assert env.bot.t("admin_check_length") not in card


async def test_live_length_issue_keeps_last_reported_rank_separate(env):
    name = "P" * 27
    env.add(name=name, roles=(2, 3))
    store = env.bot.store
    store.link(7, "eu", 100, name)
    store.reserve_contact(7, "eu", 42)
    store.record_clan_review(7, "rank_lost")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert inspection.metrics["rank_lost"] == 0
    card = report_lines(env.bot, {}, inspection)[-1]
    saved = env.bot.t("admin_sync_clan").format(detail=env.bot.t("metric_rank_lost"))
    assert saved in card.splitlines()
    assert "• " + env.bot.t("sync_clan_name_long") in card.splitlines()
    assert env.bot.t("admin_check_length") in card


@pytest.mark.parametrize("recorded", [True, False])
async def test_oversized_tagged_name_requires_manual_review(env, recorded):
    name = "P" * 27
    env.add(name=name, roles=(2, 3))
    store = env.bot.store
    store.link(7, "eu", 100, name)
    store.reserve_contact(7, "eu", 42)
    if recorded:
        store.record_clan_review(7, "clan_name_long")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, {}, inspection)[-1]
    assert env.bot.t("admin_check_length") in card
    assert card.count(env.bot.t("sync_clan_name_long")) == 1
    assert "/contacts" not in card
    assert env.bot.t("status_expected_nickname") not in card


@pytest.mark.parametrize("can_rename", [True, False])
async def test_advice_after_hierarchy_change_uses_current_permissions(env, can_rename):
    member = env.add(name="Player")
    member.nick = "Old"
    member.top_role = 10
    env.guild.me = SimpleNamespace(
        top_role=17, guild_permissions=discord.Permissions(manage_nicknames=can_rename)
    )
    store = env.bot.store
    store.link(7, "eu", 100, "Player")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, {}, inspection)[-1]
    assert (env.bot.t("sync_missing_nickname_permission") in card) is not can_rename
    action = "admin_check_resync" if can_rename else "admin_check_nickname"
    assert card.strip().endswith(env.bot.t(action))
    assert store.sync_batches("eu")[0][0]["discord_id"] == 7


@pytest.mark.parametrize("eligible", [True, False])
async def test_protected_contact_is_informational_and_still_checked(env, eligible):
    member = env.add(name="Player", roles=(2, 3))
    member.top_role = 22
    env.guild.me = SimpleNamespace(top_role=17)
    env.bot.store.link(7, "eu", 100, "Player")
    env.bot.store.reserve_contact(7, "eu", 42)
    if not eligible:
        env.clans[100] = (42, "private", "TAG")
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    view = ReportView(env.bot, {}, inspection)
    summary, card = view.pages
    assert "ℹ️ Player" in summary and env.bot.t("sync_hierarchy") in summary
    assert inspection.metrics["nickname_mismatch"] == inspection.metrics["tag_mismatch"] == 0
    assert "/resync" not in card
    if eligible:
        assert card.strip() == env.bot.t("admin_no_errors")
        assert "🔴" not in summary and view.embed().color is None
    else:
        assert env.bot.t("metric_rank_lost") in card
        assert env.bot.t("admin_check_contact") in card


@pytest.mark.parametrize(
    "reserved,name", [(True, "Player"), (False, "Player"), (False, "Player [TAG]")]
)
async def test_report_does_not_recommend_resync_for_inconsistent_contact(env, reserved, name):
    env.add(name=name, roles=(2,) if reserved else (2, 3))
    env.bot.store.link(7, "eu", 100, "Player")
    if reserved:
        env.bot.store.reserve_contact(7, "eu", 42)
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    card = report_lines(env.bot, {}, inspection)[-1]
    assert env.bot.t("admin_check_reservation") in card
    metric = "metric_reservation_without_role" if reserved else "metric_role_without_reservation"
    assert env.bot.t(metric) in card
    assert env.bot.t("status_expected_nickname") not in card
    assert env.bot.t("admin_check_resync") not in card
    if name == "Player [TAG]":
        await inspection.apply()
        assert env.bot.store.contact(7) is not None
        assert report_lines(env.bot, {}, inspection, applying=True)[-1] == env.bot.t(
            "admin_no_errors"
        )


async def test_paginated_errors_keep_each_player_and_action_together(env):
    inspection = Inspection(env.bot)
    inspection.reviews = [
        Review(i, f"Player{i}", {2}, nickname="*" * 4000, reasons=["identity_conflict"])
        for i in range(50)
    ]
    view = ReportView(env.bot, {}, inspection)
    details = [
        p
        for p, title in zip(view.pages, view.titles, strict=True)
        if title == env.bot.t("admin_errors_title")
    ]
    assert len(details) > 1
    assert sum(page.count("Discord ID ") for page in details) == 50
    for page in details:
        assert len(page) <= 4096
        for card in page.strip().split("\n\n"):
            assert card.startswith("**Player")
            assert card.endswith("→ " + env.bot.t("admin_check_identity"))


def test_report_distinguishes_unknown_and_stored_wot_names(env):
    env.bot.store.link(9, "eu", 200, "SavedPlayer")
    inspection = Inspection(env.bot)
    inspection.reviews = [
        Review(7, "MissingPlayer", {2}, reasons=["desynchronized"]),
        Review(9, "", set(), reasons=["wg_unknown", "linked_absent"]),
    ]
    lines = report_lines(env.bot, {}, inspection)
    missing = next(line for line in lines if "MissingPlayer" in line)
    assert env.bot.t("status_unknown") in missing
    assert "ID —" in missing
    stored = next(line for line in lines if "SavedPlayer" in line)
    assert env.bot.t("admin_wot_stored") in stored
    assert env.bot.t("admin_discord_absent") in stored
    assert "ID 9" in stored and "ID 200" in stored


def test_error_names_cannot_inject_mentions_markdown_or_extra_lines(env):
    inspection = Inspection(env.bot)
    name = "**Discord**\n<@175972964527767553> @everyone"
    nickname = "WoT_Name"
    inspection.reviews = [
        Review(7, name, {2}, account_id=100, nickname=nickname, reasons=["nickname_mismatch"]),
    ]
    lines = report_lines(env.bot, {}, inspection)
    details = lines[lines.index(env.bot.t("admin_errors_title")) + 1 :]
    assert len(details) == 1
    assert len(details[0].splitlines()) == 4
    assert "Discord ID 7" in details[0].splitlines()[0]
    assert "<@175972964527767553>" not in details[0] and "@everyone" not in details[0]
    assert "**Discord**" not in details[0]
    assert discord.utils.escape_markdown(nickname) in details[0]


def test_report_without_errors_has_no_member_detail_rows(env):
    inspection = Inspection(env.bot)
    inspection.complete = inspection.discord_complete = True
    inspection.reviews = [Review(7, "GoodPlayer", {2}, account_id=100, nickname="GoodPlayer")]
    lines = report_lines(env.bot, {}, inspection)
    details = lines[lines.index(env.bot.t("admin_errors_title")) + 1 :]
    assert details == [env.bot.t("admin_no_errors")]


@pytest.mark.parametrize(
    "name,contact",
    [
        ("🕯 Player", False),
        ("Player 🕯️🕯️", False),
        ("Player [TAG] 🕯", True),
        ("🕯️ Player 🕯 [TAG] 🕯️", True),
    ],
)
async def test_scan_and_import_ignore_candles_without_renaming_member(env, name, contact):
    member = env.add(
        name="Player [TAG]" if contact else "Player", roles=(2, 3) if contact else (2,)
    )
    member.nick = member.display_name = name
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert inspection.metrics["importable"] == 1
    assert inspection.metrics["nickname_mismatch"] == 0
    assert inspection.metrics["desynchronized"] == 0
    assert inspection.metrics["tag_mismatch"] == 0
    await inspection.apply()
    assert inspection.metrics["imported"] == 1
    assert env.bot.store.get(7)["nickname"] == "Player"
    if contact:
        assert env.bot.store.contact(7)["clan_id"] == 42
    assert member.nick == name
    member.edit.assert_not_awaited()


async def test_candles_do_not_hide_duplicate_players_or_invalid_tags(env):
    first = env.add()
    first.nick = "Player 🕯️"
    env.add(discord_id=8)
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert inspection.metrics["identity_conflict"] == 2
    await inspection.apply()
    assert env.bot.store.get(7) is None and env.bot.store.get(8) is None
    env.members.pop(8)
    first.nick = "Player [BAD] 🕯️"
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    assert inspection.metrics["tag_mismatch"] == 1
    assert inspection.metrics["desynchronized"] == 1


async def test_only_candles_changing_during_import_does_not_skip_valid_member(env):
    member = env.add()
    inspection = Inspection(env.bot)
    await inspection.scan(env.guild)
    member.nick = "Player 🕯️🕯️"
    await inspection.apply()
    assert inspection.metrics["imported"] == 1
    assert inspection.metrics["changed_during_scan"] == 0
    member.edit.assert_not_awaited()
