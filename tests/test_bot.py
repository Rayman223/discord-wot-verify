from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord import app_commands

from wot_verify.bot import LoginView, VerifyBot


@pytest.fixture
def bot(tmp_path):
    instance = VerifyBot(
        SimpleNamespace(
            database=str(tmp_path / "test.sqlite3"),
            state_secret="x" * 32,
            guild_id=123,
            role_id=456,
            region="eu",
        )
    )
    yield instance
    instance.store.close()


def test_persistent_view_and_commands(bot):
    assert LoginView(bot).is_persistent()
    assert {c.name for c in bot.tree.get_commands()} == {
        "setup",
        "status",
        "profile",
        "diagnose",
        "resync",
        "unlink",
        "admin_unlink",
        "admin_contact_remove",
        "contacts",
        "stats",
        "admin_import_players",
        "admin_birthday_preview",
    }


async def test_admin_permissions_enforced_at_runtime(bot):
    command = bot.tree.get_command("admin_unlink")
    interaction = SimpleNamespace(permissions=discord.Permissions.none())
    with pytest.raises(app_commands.MissingPermissions):
        await command.checks[0](interaction)


async def test_unlink_permission_failure_preserves_link(bot):
    bot.store.link(1, "eu", 10, "Player")
    member = SimpleNamespace(
        remove_roles=AsyncMock(
            side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "")
        )
    )
    bot.member = AsyncMock(return_value=member)
    bot.role = lambda _: "role"
    with pytest.raises(discord.Forbidden):
        await bot.remove(1)
    assert bot.store.get(1) is not None


async def test_admin_can_release_departed_member(bot):
    bot.store.link(1, "eu", 10, "Player")
    bot.member = AsyncMock(
        side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "")
    )
    await bot.remove(1)
    assert bot.store.get(1) is None


async def test_join_restores_role_without_renaming(bot):
    bot.store.link(1, "eu", 10, "Player")
    member = SimpleNamespace(
        id=1,
        guild=SimpleNamespace(id=123),
        add_roles=AsyncMock(),
        send=AsyncMock(),
        edit=AsyncMock(),
    )
    bot.role = lambda _: "role"
    await bot.on_member_join(member)
    member.add_roles.assert_awaited_once()
    member.send.assert_awaited_once()
    member.edit.assert_not_awaited()


async def test_rename_refusal_distinguished_from_role_failure(bot):
    bot.store.link(1, "eu", 10, "Player")
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "")
    member = SimpleNamespace(
        id=1, nick="OldName", add_roles=AsyncMock(), edit=AsyncMock(side_effect=forbidden)
    )
    bot.member = AsyncMock(return_value=member)
    bot.wg = SimpleNamespace(
        nickname=AsyncMock(return_value="Player"), creation_dates=AsyncMock(return_value={})
    )
    bot.role = lambda _: "role"
    with pytest.raises(ValueError, match="nickname_blocked"):
        await bot.sync(bot.store.get(1))
    member.add_roles.assert_awaited_once()
    member.add_roles.side_effect = forbidden
    with pytest.raises(discord.Forbidden):
        await bot.sync(bot.store.get(1))


async def test_matching_nickname_needs_no_edit(bot):
    bot.store.link(1, "eu", 10, "Player")
    member = SimpleNamespace(id=1, nick="Player", add_roles=AsyncMock(), edit=AsyncMock())
    bot.member = AsyncMock(return_value=member)
    bot.wg = SimpleNamespace(
        nickname=AsyncMock(return_value="Player"), creation_dates=AsyncMock(return_value={})
    )
    bot.role = lambda _: "role"
    await bot.sync(bot.store.get(1))
    member.edit.assert_not_awaited()
    assert bot.store.get(1)["synced_at"] > 0


async def test_matching_birthday_nickname_keeps_candles(bot):
    bot.store.link(1, "eu", 10, "Player")
    member = SimpleNamespace(id=1, nick="Player 🕯️🕯", add_roles=AsyncMock(), edit=AsyncMock())
    bot.member = AsyncMock(return_value=member)
    bot.wg = SimpleNamespace(
        nickname=AsyncMock(return_value="Player"), creation_dates=AsyncMock(return_value={})
    )
    bot.role = lambda _: "role"
    await bot.sync(bot.store.get(1))
    member.edit.assert_not_awaited()
    assert bot.store.get(1)["nickname"] == "Player"


async def test_failed_syncs_alert_once_and_success_resets_counter(bot):
    bot.store.link(1, "eu", 10, "Player")
    row = bot.store.get(1)
    error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "")
    bot.member = AsyncMock(side_effect=error)
    bot.audit.emit = AsyncMock()
    for _ in range(3):
        with pytest.raises(discord.Forbidden):
            await bot.sync(row)
    bot.audit.emit.assert_awaited_once_with("sync_failed", 1)
    bot.member.side_effect = None
    bot.member.return_value = SimpleNamespace(id=1, nick="Player", add_roles=AsyncMock())
    bot.wg = SimpleNamespace(
        nickname=AsyncMock(return_value="Player"), creation_dates=AsyncMock(return_value={})
    )
    bot.role = lambda _: "role"
    await bot.sync(row)
    bot.member.side_effect = error
    with pytest.raises(discord.Forbidden):
        await bot.sync(row)
    bot.audit.emit.assert_awaited_once_with("sync_failed", 1)


async def test_departed_member_does_not_alert_and_keeps_link(bot, caplog, monkeypatch):
    bot.store.link(1, "eu", 10, "Player")
    bot.store.sync_failure_notice(1, 100000)
    bot.member = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason=""), ""))
    bot.audit.emit = AsyncMock()
    for _ in range(3):
        with pytest.raises(discord.NotFound):
            await bot.sync(bot.store.get(1))
    monkeypatch.setattr("wot_verify.bot.asyncio.sleep", AsyncMock())
    await bot.daily_sync()
    assert not caplog.records
    bot.audit.emit.assert_not_awaited()
    assert bot.store.get(1) is not None
    assert bot.store.db.execute("SELECT count(*) FROM audit_failures").fetchone()[0] == 0
    assert bot.store.db.execute("SELECT count(*) FROM sync_issues").fetchone()[0] == 0


@pytest.mark.parametrize("reason", ["owner", "hierarchy"])
async def test_nickname_limit_succeeds_and_rechecks_after_hierarchy_change(
    bot, reason, caplog, monkeypatch
):
    bot.store.link(1, "eu", 10, "Player")
    bot.store.sync_failure_notice(1, 100000)
    bot.audit.emit = AsyncMock()
    member = SimpleNamespace(
        id=1,
        nick=None,
        display_name="Old",
        roles=[SimpleNamespace(id=456)],
        guild=SimpleNamespace(
            owner_id=1 if reason == "owner" else 2, me=SimpleNamespace(top_role=17)
        ),
        top_role=17,
        add_roles=AsyncMock(),
        edit=AsyncMock(),
    )
    bot.member = AsyncMock(return_value=member)
    bot.role = lambda _: "role"
    bot.wg = SimpleNamespace(
        nickname=AsyncMock(return_value="Player"),
        creation_dates=AsyncMock(return_value={10: 1352203200}),
    )
    bot.wg.nicknames = AsyncMock(return_value={10: "Player"})
    bot.get_guild = lambda _: SimpleNamespace(get_member=lambda _: member)
    monkeypatch.setattr("wot_verify.bot.asyncio.sleep", AsyncMock())
    assert await bot.sync(bot.store.get(1))
    assert not caplog.records
    assert bot.store.get(1)["synced_at"] > 0
    assert not bot.store.sync_batches("eu")[0]
    assert not bot.store.db.execute("SELECT * FROM audit_failures").fetchall()
    assert not bot.store.db.execute("SELECT * FROM sync_issues").fetchall()
    bot.audit.emit.assert_not_awaited()
    await bot.daily_sync()
    bot.member.assert_awaited_once()
    member.edit.assert_not_awaited()
    member.add_roles.assert_not_awaited()
    member.guild.owner_id = 2
    member.top_role = 10
    await bot.daily_sync()
    assert member.edit.await_args.kwargs["nick"] == "Player"


@pytest.mark.parametrize("contact", [True, False])
async def test_daily_check_updates_recent_game_rename_by_id(bot, monkeypatch, contact):
    monkeypatch.setattr("wot_verify.bot.asyncio.sleep", AsyncMock())
    bot.config.clan_role_id = 789
    tag = " [EU]" if contact else ""
    bot.store.link(1, "eu", 10, "Old")
    bot.store.mark_synced(1, "Old" + tag)
    roles = [SimpleNamespace(id=456)]
    if contact:
        bot.store.reserve_contact(1, "eu", 42)
        roles.append(SimpleNamespace(id=789))
    member = SimpleNamespace(id=1, nick="Old" + tag, roles=roles, edit=AsyncMock())
    bot.get_guild = lambda _: SimpleNamespace(get_member=lambda _: member)
    bot.member = AsyncMock(return_value=member)
    bot.role = lambda _: "role"
    bot.wg = SimpleNamespace(
        nicknames=AsyncMock(return_value={10: "New"}),
        nickname=AsyncMock(return_value="New"),
        clan_membership=AsyncMock(return_value=(42, "commander", "EU")),
        creation_dates=AsyncMock(return_value={}),
    )
    await bot.daily_sync()
    bot.wg.nicknames.assert_awaited_once_with([10])
    bot.wg.nickname.assert_awaited_once_with(10)
    if contact:
        bot.wg.clan_membership.assert_awaited_once_with(10)
        assert bot.store.contact_tags(1) == [tag]
    assert member.edit.await_args.kwargs["nick"] == "New" + tag
    assert bot.store.get(1)["nickname"] == "New" + tag
    assert bot.store.get(1)["account_id"] == 10
    member.nick = "New" + tag + " 🕯️"
    await bot.daily_sync()
    bot.member.assert_awaited_once()
    member.edit.assert_awaited_once()


@pytest.mark.parametrize("case", ["missing", "relinked", "unchanged"])
async def test_daily_check_ignores_unconfirmed_or_stale_names(bot, case):
    bot.store.link(1, "eu", 10, "Old")
    bot.store.mark_synced(1, "Old")
    bot.store.link(2, "com", 20, "Other")
    bot.store.mark_synced(2, "Other")
    bot.member = AsyncMock()

    async def lookup(ids):
        assert ids == [10]
        if case == "relinked":
            bot.store.unlink(1)
            bot.store.link(1, "eu", 30, "Replacement")
            bot.store.mark_synced(1, "Replacement")
            return {10: "New"}
        return {} if case == "missing" else {10: "Old"}

    bot.wg = SimpleNamespace(nicknames=lookup)
    await bot.daily_sync()
    bot.member.assert_not_awaited()
    assert bot.store.get(1)["account_id"] == (30 if case == "relinked" else 10)


async def test_technical_error_logs_only_step_and_numeric_discord_details(bot, caplog):
    bot.store.link(1, "eu", 10, "Player")
    error = discord.NotFound(
        SimpleNamespace(status=404, reason="PRIVATE"), {"code": 10004, "message": "PRIVATE"}
    )
    bot.member = AsyncMock(side_effect=error)
    with pytest.raises(discord.NotFound):
        await bot.sync(bot.store.get(1))
    assert "member=1 step=member error=NotFound status=404 code=10004" in caplog.text
    assert "PRIVATE" not in caplog.text
    assert "PRIVATE" not in str(list(bot.store.db.iterdump()))
    issue = bot.store.db.execute("SELECT * FROM sync_issues").fetchone()
    assert (issue["kind"], issue["reason"]) == ("technical", "member")
    assert bot.store.sync_batches("eu")[0]


async def test_not_found_during_role_update_still_alerts(bot):
    bot.store.link(1, "eu", 10, "Player")
    bot.member = AsyncMock(
        return_value=SimpleNamespace(
            id=1,
            nick="Player",
            add_roles=AsyncMock(
                side_effect=discord.NotFound(SimpleNamespace(status=404, reason=""), "")
            ),
        )
    )
    bot.wg = SimpleNamespace(
        nickname=AsyncMock(return_value="Player"), creation_dates=AsyncMock(return_value={})
    )
    bot.role = lambda _: "role"
    bot.audit.emit = AsyncMock()
    for _ in range(2):
        with pytest.raises(discord.NotFound):
            await bot.sync(bot.store.get(1))
    bot.audit.emit.assert_awaited_once_with("sync_failed", 1)


async def test_resync_still_refreshes_immediately_without_waiting_for_daily_job(bot):
    bot.store.link(1, "eu", 10, "Old")
    bot.store.mark_synced(1, "Old")
    bot.wg = SimpleNamespace(
        nickname=AsyncMock(return_value="New"), creation_dates=AsyncMock(return_value={})
    )
    bot.role = lambda _: "role"
    member = SimpleNamespace(id=1, roles=[SimpleNamespace(id=456)], nick="Old", edit=AsyncMock())
    bot.member = AsyncMock(return_value=member)
    interaction = SimpleNamespace(user=member, response=AsyncMock(), followup=AsyncMock())
    command = bot.tree.get_command("resync")
    await command.callback(interaction)
    member.edit.assert_awaited_once()
    assert member.edit.await_args.kwargs["nick"] == "New"
    interaction.followup.send.assert_awaited_once_with(bot.t("synced"), ephemeral=True)
    member.guild = SimpleNamespace(owner_id=1)
    interaction.followup.send.reset_mock()
    await command.callback(interaction)
    member.edit.assert_awaited_once()
    interaction.followup.send.assert_awaited_once_with(bot.t("synced_unchanged"), ephemeral=True)
