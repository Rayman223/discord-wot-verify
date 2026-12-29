import asyncio
import sqlite3
from dataclasses import dataclass, field, replace
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from wot_verify.bot import LoginView, VerifyBot
from wot_verify.config import Config
from wot_verify.promotion_store import PromotionStore
from wot_verify.promotions import PromotionDecisionView, Promotions, safe_url
from wot_verify.reports import diagnose_report
from wot_verify.store import Store


@dataclass(order=True)
class Role:
    position: int
    id: int
    permissions: discord.Permissions = field(
        default_factory=discord.Permissions.none, compare=False
    )
    managed: bool = field(default=False, compare=False)
    mentionable: bool = field(default=False, compare=False)

    def is_default(self):
        return self.id == 1

    @property
    def mention(self):
        return f"<@&{self.id}>"


async def history(messages):
    for message in reversed(messages):
        yield message


class DiscordScenario:
    def __init__(self, bot):
        self.bot = bot
        self.bot._connection.user = SimpleNamespace(id=50)
        self.player = Role(1, bot.config.role_id)
        self.moderator = Role(10, 4)
        self.contributor = Role(2, 5)
        self.roles = {role.id: role for role in (self.player, self.moderator, self.contributor)}
        self.member = SimpleNamespace(id=7, roles=[self.player], add_roles=AsyncMock())
        self.staff = SimpleNamespace(id=8, roles=[self.moderator])
        self.me = SimpleNamespace(
            id=50, top_role=Role(20, 50), guild_permissions=discord.Permissions(manage_roles=True)
        )
        self.bot_perms = discord.Permissions(
            view_channel=True,
            read_message_history=True,
            embed_links=True,
            send_messages_in_threads=True,
            create_private_threads=True,
            manage_threads=True,
            mention_everyone=True,
        )
        self.mod_perms = discord.Permissions(
            view_channel=True, read_message_history=True, manage_threads=True
        )
        self.member_perms = discord.Permissions(view_channel=True, read_message_history=True)
        self.parent = Mock(spec=discord.TextChannel)
        self.parent.id = 12
        self.parent.type = discord.ChannelType.text
        self.parent.permissions_for.side_effect = self.permissions_for
        self.channels = {}
        self.interaction_ids = count(100)
        self.message_ids = count(60)
        self.guild = SimpleNamespace(
            id=1,
            me=self.me,
            get_role=self.roles.get,
            get_channel=lambda channel_id: self.parent if channel_id == 12 else None,
            fetch_channel=AsyncMock(side_effect=self.channels.__getitem__),
            fetch_member=AsyncMock(return_value=self.member),
            active_threads=AsyncMock(side_effect=lambda: list(self.channels.values())),
        )
        self.parent.create_thread = AsyncMock(side_effect=self.create_thread)
        self.parent.archived_threads = Mock(side_effect=lambda **_: history([]))

    def permissions_for(self, target):
        if target is self.me:
            return self.bot_perms
        if target is self.moderator:
            return self.mod_perms
        return self.member_perms

    async def create_thread(self, *, name, type, invitable):
        thread = Mock(spec=discord.Thread)
        thread.id = 30 + len(self.channels)
        thread.name, thread.type, thread.invitable = name, type, invitable
        thread.parent_id, thread.owner_id = self.parent.id, self.me.id
        thread.archived = thread.locked = False
        thread.jump_url = f"https://discord.com/channels/1/{thread.id}"
        thread.messages = []
        thread.member_ids = set()
        thread.add_user = AsyncMock(side_effect=lambda member: thread.member_ids.add(member.id))

        async def fetch_member(member_id):
            if member_id not in thread.member_ids:
                raise discord.NotFound(
                    SimpleNamespace(status=404, reason="Not Found"), "Unknown Thread Member"
                )
            return SimpleNamespace(id=member_id)

        thread.fetch_member = AsyncMock(side_effect=fetch_member)

        async def edit(**changes):
            for key, value in changes.items():
                setattr(thread, key, value)
            return thread

        async def send(content, **kwargs):
            message = SimpleNamespace(
                id=next(self.message_ids),
                author=self.bot.user,
                content=content,
                embeds=[kwargs["embed"]],
                edit=AsyncMock(),
            )
            thread.messages.append(message)
            return message

        async def fetch_message(message_id):
            for message in thread.messages:
                if message.id == message_id:
                    return message
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
            )

        thread.fetch_message = AsyncMock(side_effect=fetch_message)
        thread.edit = AsyncMock(side_effect=edit)
        thread.send = AsyncMock(side_effect=send)
        thread.history = Mock(side_effect=lambda **_: history(thread.messages))
        self.channels[thread.id] = thread
        return thread

    def interaction(self, *, user=None, thread=None):
        return SimpleNamespace(
            id=next(self.interaction_ids),
            guild_id=1,
            guild=self.guild,
            user=self.member if user is None else user,
            channel=thread if thread is not None else self.parent,
            channel_id=thread.id if thread is not None else self.parent.id,
            message=thread.messages[0] if thread is not None else None,
            response=SimpleNamespace(
                send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock()
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def submit(self):
        await self.bot.promotions.submit(
            self.interaction(), ("WoT Twitch", "Tank guides @everyone", "https://twitch.tv/wot")
        )
        return self.channels[30]

    def reopen(self):
        self.bot.store.close()
        self.bot.store = Store(self.bot.config.database)
        self.bot.promotions = Promotions(self.bot)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    bot = VerifyBot(
        Config(
            discord_token="test",
            wg_app_id="test",
            state_secret="x" * 32,
            guild_id=1,
            role_id=2,
            public_url="https://example.test",
            database=str(tmp_path / "promotion.sqlite3"),
            promotion_channel_id=12,
            moderator_role_id=4,
            contributor_role_id=5,
            locale="fr",
        )
    )
    test_discord = DiscordScenario(bot)
    monkeypatch.setattr(
        discord.abc.GuildChannel,
        "permissions_for",
        lambda channel, target: test_discord.permissions_for(target),
    )
    yield test_discord
    bot.store.close()


async def test_panel_privately_directs_non_player_to_verification(scenario):
    scenario.member.roles.remove(scenario.player)
    click = scenario.interaction()

    await LoginView(scenario.bot).children[-1].callback(click)

    click.response.send_message.assert_awaited_once_with(
        scenario.bot.t("promotion_player_required"), ephemeral=True
    )
    assert "Se connecter avec Wargaming" in click.response.send_message.await_args.args[0]
    scenario.parent.create_thread.assert_not_awaited()


async def test_form_submission_rechecks_player_role(scenario):
    form_click = scenario.interaction()
    await scenario.bot.promotions.show_form(form_click)
    form = form_click.response.send_modal.await_args.args[0]
    form.name._value = "WoT Twitch"
    form.description._value = "Tank guides"
    scenario.member.roles.remove(scenario.player)
    submit = scenario.interaction()

    await form.on_submit(submit)

    submit.response.send_message.assert_awaited_once_with(
        scenario.bot.t("promotion_player_required"), ephemeral=True
    )
    assert scenario.bot.promotions.store.open_request(1, scenario.member.id) is None
    scenario.parent.create_thread.assert_not_awaited()


async def test_panel_form_submission_and_repeat_reuses_private_thread(scenario):
    bot = scenario.bot
    panel = LoginView(bot)
    panel_button = panel.children[-1]
    assert panel.is_persistent() and panel_button.label == "Faire sa pub"
    click = scenario.interaction()
    await panel_button.callback(click)
    prompt = click.response.send_message.await_args
    assert prompt.kwargs["ephemeral"] and "World of Tanks" in prompt.args[0]

    form_click = scenario.interaction()
    await prompt.kwargs["view"].children[0].callback(form_click)
    form = form_click.response.send_modal.await_args.args[0]
    form.name._value = "WoT Twitch"
    form.description._value = "Tank guides @everyone"
    form.link._value = "https://www.twitch.tv/wot"
    submit = scenario.interaction()
    await form.on_submit(submit)

    thread = scenario.channels[30]
    scenario.parent.create_thread.assert_awaited_once_with(
        name=f"promotion-{submit.id}", type=discord.ChannelType.private_thread, invitable=False
    )
    thread.add_user.assert_awaited_once_with(scenario.member)
    posted = thread.send.await_args
    assert posted.args == ("<@&4>",)
    assert posted.kwargs["allowed_mentions"].to_dict() == {"roles": [4], "parse": []}
    assert posted.kwargs["view"].is_persistent() and posted.kwargs["view"].is_finished()
    assert "twitch.tv/wot" in posted.kwargs["embed"].fields[-1].value
    assert thread.jump_url in submit.followup.send.await_args.args[0]

    scenario.reopen()
    repeated = scenario.interaction()
    await LoginView(bot).children[-1].callback(repeated)
    assert thread.jump_url in repeated.followup.send.await_args.args[0]
    thread.send.assert_awaited_once()
    scenario.parent.create_thread.assert_awaited_once()

    bot.config = replace(bot.config, promotion_channel_id=0)
    assert all(button.custom_id != "wot:promotion:v1" for button in LoginView(bot).children)


async def test_uncached_parent_is_fetched_for_submission_and_repeat(scenario):
    scenario.guild.get_channel = lambda channel_id: None
    scenario.guild.fetch_channel.side_effect = lambda channel_id: (
        scenario.parent if channel_id == 12 else scenario.channels[channel_id]
    )
    thread = await scenario.submit()
    click = scenario.interaction()
    await LoginView(scenario.bot).children[-1].callback(click)
    assert thread.jump_url in click.followup.send.await_args.args[0]
    scenario.parent.create_thread.assert_awaited_once()


async def test_uncached_parent_from_another_guild_gives_private_error(scenario):
    scenario.guild.get_channel = lambda channel_id: None
    scenario.guild.fetch_channel.side_effect = discord.InvalidData("Different guild")
    click = scenario.interaction()

    await scenario.bot.promotions.submit(click, ("WoT", "Tank guides", ""))

    click.followup.send.assert_awaited_once_with(
        scenario.bot.t("promotion_unavailable"), ephemeral=True
    )
    assert scenario.bot.promotions.store.open_request(1, scenario.member.id) is None
    scenario.parent.create_thread.assert_not_awaited()


@pytest.mark.parametrize("problem", ["permission", "hierarchy"])
async def test_grant_permission_is_only_required_when_accepting(scenario, problem):
    if problem == "permission":
        scenario.me.guild_permissions.manage_roles = False
    else:
        scenario.contributor.position = 30
    thread = await scenario.submit()
    accept = PromotionDecisionView(scenario.bot.promotions).children[0].callback
    attempt = scenario.interaction(user=scenario.staff, thread=thread)
    await accept(attempt)
    scenario.member.add_roles.assert_not_awaited()
    attempt.followup.send.assert_awaited_once_with(
        scenario.bot.t("promotion_role_failed"), ephemeral=True
    )
    scenario.me.guild_permissions.manage_roles = True
    scenario.contributor.position = 2
    await accept(scenario.interaction(user=scenario.staff, thread=thread))
    scenario.member.add_roles.assert_awaited_once()


@pytest.mark.parametrize("problem", ["promotion_diagnose_grant_threads", "diagnose_role_invalid"])
async def test_required_promotion_checks_are_logged(scenario, caplog, problem):
    if problem == "diagnose_role_invalid":
        scenario.contributor.permissions.administrator = True
    else:
        scenario.bot_perms.create_private_threads = False
    click = scenario.interaction()
    await scenario.bot.promotions.submit(click, ("WoT", "Tank guides", ""))
    click.followup.send.assert_awaited_once_with(
        scenario.bot.t("promotion_unavailable"), ephemeral=True
    )
    scenario.parent.create_thread.assert_not_awaited()
    assert problem in caplog.text
    assert "Tank guides" not in caplog.text


@pytest.mark.parametrize("recorded_message", [True, False])
async def test_panel_directs_member_who_left_thread_to_moderation(scenario, recorded_message):
    thread = await scenario.submit()
    thread.member_ids.remove(scenario.member.id)
    if not recorded_message:
        # Discord posted the summary, but the bot lost the response before saving its ID.
        with scenario.bot.store.db:
            scenario.bot.store.db.execute("UPDATE promotions SET message_id=NULL")
    scenario.reopen()

    repeated = scenario.interaction()
    await LoginView(scenario.bot).children[-1].callback(repeated)

    repeated.followup.send.assert_awaited_once_with(
        scenario.bot.t("promotion_thread_access_lost"), ephemeral=True
    )
    thread.fetch_member.assert_awaited_once_with(scenario.member.id)
    thread.add_user.assert_awaited_once_with(scenario.member)
    thread.send.assert_awaited_once()
    request = scenario.bot.promotions.store.open_request(1, scenario.member.id)
    assert request["message_id"] == thread.messages[0].id


async def test_panel_links_thread_for_moderator_who_has_not_joined(scenario):
    thread = await scenario.submit()
    thread.member_ids.clear()
    scenario.member_perms.manage_threads = True

    repeated = scenario.interaction()
    await LoginView(scenario.bot).children[-1].callback(repeated)

    assert thread.jump_url in repeated.followup.send.await_args.args[0]
    thread.fetch_member.assert_not_awaited()
    thread.add_user.assert_awaited_once_with(scenario.member)


async def test_submission_reconciles_thread_and_ping_after_lost_responses(scenario):
    service = scenario.bot.promotions
    create = scenario.parent.create_thread.side_effect

    async def lose_create_response(**kwargs):
        await create(**kwargs)
        raise TimeoutError

    scenario.parent.create_thread.side_effect = lose_create_response
    await service.submit(scenario.interaction(), ("WoT", "Tank guides", ""))
    row = service.store.open_request(1, scenario.member.id)
    assert row["thread_id"] is None
    thread = scenario.channels[30]
    send = thread.send.side_effect

    async def lose_send_response(*args, **kwargs):
        await send(*args, **kwargs)
        raise TimeoutError

    thread.send.side_effect = lose_send_response
    await service.start(scenario.interaction())
    row = service.store.open_request(1, scenario.member.id)
    assert row["thread_id"] == thread.id and row["message_id"] is None
    scenario.reopen()
    await scenario.bot.promotions.start(scenario.interaction())
    row = scenario.bot.promotions.store.open_request(1, scenario.member.id)
    assert row["message_id"] == thread.messages[0].id
    thread.send.assert_awaited_once()
    scenario.parent.create_thread.assert_awaited_once()


async def test_retry_after_database_restore_does_not_reuse_an_old_private_thread(scenario):
    previous_thread = await scenario.submit()
    with scenario.bot.store.db:
        # Discord still has the thread, but the restored snapshot predates it.
        scenario.bot.store.db.execute("DELETE FROM promotions")
    new_member = SimpleNamespace(id=9, roles=[scenario.player])
    submission = scenario.interaction(user=new_member)
    create = scenario.parent.create_thread.side_effect
    scenario.parent.create_thread.side_effect = TimeoutError
    await scenario.bot.promotions.submit(submission, ("WoT", "Replays", ""))

    scenario.reopen()
    scenario.parent.create_thread.side_effect = create
    await scenario.bot.promotions.start(scenario.interaction(user=new_member))
    new_thread = scenario.channels[31]
    assert new_thread.name == f"promotion-{submission.id}"
    new_thread.add_user.assert_awaited_once_with(new_member)
    previous_thread.add_user.assert_awaited_once_with(scenario.member)
    previous_thread.send.assert_awaited_once()


async def test_deleted_moderation_message_is_replaced_without_another_role_ping(scenario):
    thread = await scenario.submit()
    original = thread.messages.pop()
    send = thread.send.side_effect

    async def lose_send_response(*args, **kwargs):
        await send(*args, **kwargs)
        raise TimeoutError

    thread.send.side_effect = lose_send_response
    await scenario.bot.promotions.start(scenario.interaction())
    assert thread.send.await_args.args == (None,)
    assert thread.send.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}

    scenario.reopen()
    scenario.me.guild_permissions.manage_roles = False
    await scenario.bot.promotions.start(scenario.interaction())
    request = scenario.bot.promotions.store.for_thread(1, thread.id)
    assert request["message_id"] == thread.messages[0].id != original.id
    assert thread.send.await_count == 2

    click = scenario.interaction(user=scenario.staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[1].callback(click)
    click.response.send_modal.assert_awaited_once()


async def test_deleted_parent_does_not_block_member_after_channel_change(scenario):
    service = scenario.bot.promotions
    scenario.parent.create_thread.side_effect = TimeoutError
    await service.submit(scenario.interaction(), ("WoT", "Tank guides", ""))
    assert service.store.open_request(1, scenario.member.id)["thread_id"] is None

    scenario.bot.config = replace(scenario.bot.config, promotion_channel_id=13)
    scenario.parent.id = 13
    scenario.guild.get_channel = lambda channel_id: scenario.parent if channel_id == 13 else None
    scenario.guild.fetch_channel.side_effect = discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel"
    )
    await service.start(scenario.interaction())
    assert service.store.open_request(1, scenario.member.id) is None

    scenario.parent.create_thread.side_effect = scenario.create_thread
    await service.submit(scenario.interaction(), ("WoT", "Tank guides", ""))
    assert service.store.open_request(1, scenario.member.id)["channel_id"] == 13


async def test_concurrent_submissions_reserve_one_request_and_one_ping(scenario):
    service = scenario.bot.promotions
    await asyncio.gather(
        service.submit(scenario.interaction(), ("WoT Twitch", "Tank guides", "")),
        service.submit(scenario.interaction(), ("WoT YouTube", "Tank battles", "")),
    )
    scenario.parent.create_thread.assert_awaited_once()
    scenario.channels[30].send.assert_awaited_once()


async def test_persistent_moderation_restricts_access_and_applies_one_decision(scenario):
    thread = await scenario.submit()
    scenario.reopen()
    view = PromotionDecisionView(scenario.bot.promotions)
    outsider = scenario.interaction(thread=thread)
    await view.children[0].callback(outsider)
    outsider.response.send_message.assert_awaited_once_with(
        scenario.bot.t("promotion_mod_only"), ephemeral=True
    )

    staff_click = scenario.interaction(user=scenario.staff, thread=thread)
    await view.children[1].callback(staff_click)
    form = staff_click.response.send_modal.await_args.args[0]
    form.reason._value = "Pas lié à World of Tanks."
    lost_role = scenario.interaction(user=scenario.member, thread=thread)
    await form.on_submit(lost_role)
    lost_role.response.send_message.assert_awaited_once_with(
        scenario.bot.t("promotion_mod_only"), ephemeral=True
    )
    thread.messages[0].edit.assert_not_awaited()

    other_staff = SimpleNamespace(id=9, roles=[scenario.moderator])
    first = scenario.interaction(user=other_staff, thread=thread)
    second = scenario.interaction(user=scenario.staff, thread=thread)
    await asyncio.gather(view.children[0].callback(first), form.on_submit(second))
    row = scenario.bot.promotions.store.for_thread(1, thread.id)
    assert row["decision"] == "accepted" and row["closed"] and row["role_granted"]
    thread.messages[0].edit.assert_awaited_once_with(view=None)
    scenario.member.add_roles.assert_awaited_once()
    assert scenario.contributor == scenario.member.add_roles.await_args.args[0]
    assert len(thread.messages) == 2
    assert "Contributeur" in thread.messages[1].embeds[0].description
    assert thread.send.await_args.kwargs["allowed_mentions"].to_dict() == {
        "users": [scenario.member.id],
        "parse": [],
    }
    thread.edit.assert_not_awaited()


async def test_refusal_removes_buttons_before_archiving_and_rejects_late_click(scenario):
    thread = await scenario.submit()
    view = PromotionDecisionView(scenario.bot.promotions)
    click = scenario.interaction(user=scenario.staff, thread=thread)
    await view.children[1].callback(click)
    form = click.response.send_modal.await_args.args[0]
    click.message.edit.assert_not_awaited()

    async def remove_buttons(*, view):
        assert view is None
        assert "Hors sujet" in thread.messages[1].embeds[0].description
        thread.edit.assert_not_awaited()

    click.message.edit.side_effect = remove_buttons
    form.reason._value = "Hors sujet"
    await form.on_submit(scenario.interaction(user=scenario.staff, thread=thread))
    click.message.edit.assert_awaited_once_with(view=None)
    assert thread.locked and thread.archived

    late = scenario.interaction(
        user=SimpleNamespace(id=9, roles=[scenario.moderator]), thread=thread
    )
    await view.children[0].callback(late)
    late.response.send_message.assert_awaited_once_with(
        scenario.bot.t("promotion_closed"), ephemeral=True
    )
    scenario.member.add_roles.assert_not_awaited()
    assert len(thread.messages) == 2


@pytest.mark.parametrize("decision", ["accepted", "refused"])
async def test_failed_button_removal_does_not_reopen_decision(scenario, decision, caplog):
    thread = await scenario.submit()
    service = scenario.bot.promotions
    click = scenario.interaction(user=scenario.staff, thread=thread)
    click.message.edit.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
    )
    await service.decide(
        click, click.message, decision, "Hors sujet" if decision == "refused" else None
    )

    assert "Could not remove buttons" in caplog.text
    assert service.store.for_thread(1, thread.id)["closed"]
    assert thread.archived == thread.locked == (decision == "refused")
    late = scenario.interaction(user=scenario.staff, thread=thread)
    await service.ask_reason(late)
    late.response.send_message.assert_awaited_once_with(
        scenario.bot.t("promotion_closed"), ephemeral=True
    )
    assert len(thread.messages) == 2


async def test_refusal_posts_reason_before_lock_and_retry_uses_the_same_reason(scenario):
    thread = await scenario.submit()
    service = scenario.bot.promotions
    view = PromotionDecisionView(service)
    staff_click = scenario.interaction(user=scenario.staff, thread=thread)
    await view.children[1].callback(staff_click)
    form = staff_click.response.send_modal.await_args.args[0]
    form.reason._value = "Ajoutez un exemple de contenu WoT."
    edit = thread.edit.side_effect
    thread.edit.side_effect = TimeoutError
    submission = scenario.interaction(user=scenario.staff, thread=thread)
    await form.on_submit(submission)
    submission.followup.send.assert_awaited_once_with(
        scenario.bot.t("promotion_archive_failed"), ephemeral=True
    )
    assert "Ajoutez un exemple" in thread.messages[1].embeds[0].description
    assert service.store.open_request(1, scenario.member.id)["published"]
    retry_view = staff_click.message.edit.await_args.kwargs["view"]
    (retry_button,) = retry_view.children
    assert retry_button.label == scenario.bot.t("promotion_retry_archive")
    assert retry_button.custom_id == view.children[1].custom_id

    scenario.reopen()
    thread.edit.side_effect = edit
    retry = scenario.interaction(user=scenario.staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[1].callback(retry)
    assert retry.message.edit.await_args.kwargs == {"view": None}
    assert thread.locked and thread.archived
    assert len(thread.messages) == 2
    assert scenario.bot.promotions.store.open_request(1, scenario.member.id) is None
    scenario.member.add_roles.assert_not_awaited()

    await scenario.bot.promotions.submit(scenario.interaction(), ("WoT", "Version corrigée", ""))
    assert len(scenario.channels) == 2


@pytest.mark.parametrize("interrupted", [True, False])
async def test_panel_finishes_published_refusal_without_a_retry_button(scenario, interrupted):
    thread = await scenario.submit()
    click = scenario.interaction(user=scenario.staff, thread=thread)
    service = scenario.bot.promotions
    edit = thread.edit.side_effect
    if interrupted:
        thread.edit.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await service.decide(click, click.message, "refused", "Hors sujet")
        click.message.edit.assert_awaited_once_with(view=None)
    else:
        thread.edit.side_effect = TimeoutError
        click.message.edit.side_effect = [None, TimeoutError]
        await service.decide(click, click.message, "refused", "Hors sujet")
        click.followup.send.assert_awaited_once_with(
            scenario.bot.t("promotion_archive_failed"), ephemeral=True
        )
        click.message.edit.side_effect = None

    assert service.store.open_request(1, scenario.member.id)["published"]
    scenario.reopen()
    thread.edit.side_effect = edit
    thread.get_partial_message.return_value = click.message
    panel = scenario.interaction()
    await scenario.bot.promotions.start(panel)

    panel.followup.send.assert_awaited_once_with(
        scenario.bot.t("promotion_start_again"), ephemeral=True
    )
    thread.get_partial_message.assert_called_once_with(click.message.id)
    assert thread.locked and thread.archived
    assert click.message.edit.await_args.kwargs == {"view": None}
    assert len(thread.messages) == 2
    row = scenario.bot.promotions.store.for_thread(1, thread.id)
    assert row["closed"] and row["moderator_id"] == scenario.staff.id
    assert row["decision"] == "refused" and row["reason"] == "Hors sujet"


async def test_failed_grant_and_lost_notification_can_be_retried(scenario):
    thread = await scenario.submit()
    member = scenario.member
    staff = scenario.staff
    member.add_roles.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
    )
    fail = scenario.interaction(user=staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[0].callback(fail)
    assert scenario.bot.t("promotion_role_failed") == fail.followup.send.await_args.args[0]
    assert scenario.bot.promotions.store.open_request(1, member.id)["decision"] is None
    fail.message.edit.assert_not_awaited()
    thread.send.assert_awaited_once()

    member.add_roles.side_effect = None
    send = thread.send.side_effect

    async def post_and_lose_response(*args, **kwargs):
        await send(*args, **kwargs)
        raise TimeoutError

    thread.send.side_effect = post_and_lose_response
    accept = scenario.interaction(user=staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[0].callback(accept)
    assert scenario.bot.promotions.store.open_request(1, member.id)["role_granted"]
    assert scenario.bot.t("promotion_decision_retry") == accept.followup.send.await_args.args[0]
    accept.message.edit.assert_not_awaited()
    scenario.reopen()
    await (
        PromotionDecisionView(scenario.bot.promotions)
        .children[0]
        .callback(scenario.interaction(user=staff, thread=thread))
    )
    assert member.add_roles.await_count == 2
    accept.message.edit.assert_awaited_once_with(view=None)
    assert len(thread.messages) == 2 and thread.send.await_count == 2
    assert scenario.bot.promotions.store.open_request(1, member.id) is None


async def test_acceptance_requires_applicant_to_still_have_player_role(scenario):
    thread = await scenario.submit()
    scenario.member.roles.remove(scenario.player)
    accept = PromotionDecisionView(scenario.bot.promotions).children[0].callback
    attempt = scenario.interaction(user=scenario.staff, thread=thread)

    await accept(attempt)

    attempt.followup.send.assert_awaited_once_with(
        scenario.bot.t("promotion_applicant_player_required"), ephemeral=True
    )
    scenario.member.add_roles.assert_not_awaited()
    assert scenario.bot.promotions.store.open_request(1, scenario.member.id)["decision"] is None

    scenario.member.roles.append(scenario.player)
    await accept(scenario.interaction(user=scenario.staff, thread=thread))
    scenario.member.add_roles.assert_awaited_once()
    assert scenario.bot.promotions.store.open_request(1, scenario.member.id) is None


async def test_uncertain_grant_is_reconciled_even_after_bot_loses_manage_roles(scenario):
    thread = await scenario.submit()
    member = scenario.member

    async def grant_then_lose_response(*args, **kwargs):
        member.roles.append(scenario.contributor)
        raise TimeoutError

    member.add_roles.side_effect = grant_then_lose_response
    first = scenario.interaction(user=scenario.staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[0].callback(first)
    assert first.followup.send.await_args.args[0] == scenario.bot.t("promotion_role_failed")

    scenario.reopen()
    scenario.me.guild_permissions.manage_roles = False
    retry = scenario.interaction(user=scenario.staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[0].callback(retry)
    row = scenario.bot.promotions.store.for_thread(1, thread.id)
    assert row["closed"] and row["role_granted"] and row["decision"] == "accepted"
    member.add_roles.assert_awaited_once()
    assert "Contributeur" in thread.messages[-1].embeds[0].description


async def test_grant_error_keeps_acceptance_if_the_result_cannot_be_read(scenario):
    thread = await scenario.submit()
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
    scenario.member.add_roles.side_effect = forbidden
    scenario.guild.fetch_member.side_effect = [scenario.member, forbidden]

    attempt = scenario.interaction(user=scenario.staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[0].callback(attempt)
    assert attempt.followup.send.await_args.args[0] == scenario.bot.t("promotion_role_failed")
    row = scenario.bot.promotions.store.for_thread(1, thread.id)
    assert row["decision"] == "accepted" and not row["closed"]

    refuse = scenario.interaction(user=scenario.staff, thread=thread)
    await PromotionDecisionView(scenario.bot.promotions).children[1].callback(refuse)
    refuse.response.send_message.assert_awaited_once_with(
        scenario.bot.t("promotion_other_decision"), ephemeral=True
    )


@pytest.mark.parametrize("in_thread", [False, True])
async def test_diagnose_checks_permissions_on_uncached_promotion_channel(scenario, in_thread):
    scenario.guild.get_channel = lambda channel_id: None
    scenario.guild.fetch_channel.side_effect = None
    scenario.guild.fetch_channel.return_value = scenario.parent
    scenario.bot_perms.create_private_threads = False
    click = scenario.interaction()
    if in_thread:
        click.channel = Mock(spec=discord.Thread)
        click.channel.parent = None
        click.channel.permissions_for.side_effect = discord.ClientException(
            "Parent channel not found"
        )
        click.app_permissions = discord.Permissions(
            view_channel=True, read_message_history=True, send_messages_in_threads=True
        )
    bot = scenario.bot

    await bot.tree.get_command("diagnose").callback(click)

    scenario.guild.fetch_channel.assert_awaited_once_with(scenario.parent.id)
    report = click.followup.send.await_args.kwargs["embed"]
    fields = {f.name: f.value for f in report.fields}
    if in_thread:
        assert fields[bot.t("diagnose_send_messages")] == bot.t("diagnose_ok")
        assert fields[bot.t("diagnose_embed_links")] == bot.t("diagnose_grant_embed")
    assert fields[bot.t("promotion_diagnose_parent")] == bot.t("diagnose_ok")
    assert fields[bot.t("promotion_diagnose_threads")] == bot.t("promotion_diagnose_grant_threads")


@pytest.mark.parametrize(
    ("failure", "advice"),
    [
        (discord.InvalidData("Different guild"), "promotion_diagnose_text_channel"),
        (
            discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), ""),
            "promotion_diagnose_grant_access",
        ),
        (TimeoutError(), "diagnose_channel_unknown"),
    ],
)
async def test_diagnose_reports_promotion_channel_lookup_failure(scenario, failure, advice):
    scenario.guild.get_channel = lambda channel_id: None
    scenario.guild.fetch_channel.side_effect = failure
    bot = scenario.bot
    report = await diagnose_report(bot, scenario.interaction())
    fields = {f.name: f.value for f in report.fields}
    assert fields[bot.t("promotion_diagnose_parent")] == bot.t(advice)


async def test_diagnose_validates_promotion_parent_permissions_and_roles(scenario):
    bot = scenario.bot
    click = scenario.interaction()
    click.channel = None
    scenario.parent.permissions_for.side_effect = lambda target: (
        discord.Permissions(view_channel=True, read_message_history=True)
        if target is scenario.me
        else scenario.permissions_for(target)
    )
    fields = {f.name: f.value for f in (await diagnose_report(bot, click)).fields}
    for key in ("parent", "access", "threads", "moderator", "ping", "contributor"):
        assert fields[bot.t(f"promotion_diagnose_{key}")] == bot.t("diagnose_ok")

    scenario.bot_perms.update(create_private_threads=False, mention_everyone=False)
    scenario.mod_perms.update(manage_threads=False)
    scenario.contributor.position = 30
    fields = {f.name: f.value for f in (await diagnose_report(bot, click)).fields}
    for key in ("threads", "moderator", "ping"):
        assert fields[bot.t(f"promotion_diagnose_{key}")] == bot.t(
            f"promotion_diagnose_grant_{key}"
        )
    assert fields[bot.t("promotion_diagnose_contributor")] == bot.t("diagnose_role_hierarchy")

    bot.config = replace(bot.config, promotion_channel_id=99)
    scenario.guild.fetch_channel.side_effect = discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel"
    )
    fields = {f.name: f.value for f in (await diagnose_report(bot, click)).fields}
    assert fields[bot.t("promotion_diagnose_parent")] == bot.t("promotion_diagnose_text_channel")


def test_promotion_migration_upgrades_existing_store_and_enforces_unique_open_request(tmp_path):
    path = tmp_path / "existing.sqlite3"
    migrations = Path(__file__).resolve().parents[1] / "wot_verify" / "migrations"
    with sqlite3.connect(path) as old:
        old.execute("CREATE TABLE migrations (name TEXT PRIMARY KEY)")
        for migration in sorted(migrations.glob("0*.sql")):
            if migration.name.startswith("011_"):
                break
            old.executescript(migration.read_text())
            old.execute("INSERT INTO migrations VALUES (?)", (migration.name,))
        old.execute("INSERT INTO links VALUES (7, 'eu', 42, 'Player', 0)")
    old.close()

    connection = Store(str(path))
    assert connection.get(7)["nickname"] == "Player"
    requests = PromotionStore(connection.db)
    first, created = requests.reserve(100, 1, 7, 12, "first", "WoT", "")
    assert created
    second, created = requests.reserve(101, 1, 7, 12, "duplicate", "WoT", "")
    assert not created and second["id"] == first["id"]
    requests.close(first["id"])
    _, created = requests.reserve(102, 1, 7, 12, "new", "WoT", "")
    assert created
    connection.close()


@pytest.mark.parametrize(
    ("url", "valid"),
    [
        ("", True),
        ("https://www.youtube.com/watch?v=abc", True),
        ("https://example.test:0/wot", False),
        ("https://example.test:invalid/wot", False),
        ("https://user@example.test/wot", False),
        ("https://example.test/a b", False),
        ("javascript:alert(1)", False),
    ],
)
def test_promotion_url_validation(url, valid):
    assert safe_url(url) is valid
