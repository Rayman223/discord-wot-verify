import asyncio
import logging
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import aiohttp
import discord

from .promotion_store import PromotionStore

log = logging.getLogger(__name__)
IO_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)


def parent_is_text(channel):
    return isinstance(channel, discord.TextChannel) and channel.type == discord.ChannelType.text


async def promotion_parent(guild, channel_id):
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.InvalidData:
            # A different guild or an unsupported channel type is not a deletion.
            return None
    return channel


def contributor_problem(guild, config, *, check_grant=True):
    role = guild.get_role(config.contributor_role_id)
    if role is None:
        return "diagnose_role_missing"
    if (
        role.is_default()
        or role.managed
        or role.permissions.administrator
        or role.id
        in {config.moderator_role_id, config.role_id, config.clan_role_id, config.visitor_role_id}
    ):
        return "diagnose_role_invalid"
    if check_grant and role >= guild.me.top_role:
        return "diagnose_role_hierarchy"
    if check_grant and not guild.me.guild_permissions.manage_roles:
        return "diagnose_grant_roles"
    return None


def channel_checks(channel, me, moderator):
    # Resolve inherited permissions before the parent text channel masks
    # Embed Links and role mentions for bots that can only post in threads.
    permissions = discord.abc.GuildChannel.permissions_for(channel, me)
    yield (
        "promotion_diagnose_access",
        (
            None
            if permissions.view_channel
            and permissions.read_message_history
            and permissions.embed_links
            else "promotion_diagnose_grant_access"
        ),
    )
    yield (
        "promotion_diagnose_threads",
        (
            None
            if permissions.create_private_threads
            and permissions.manage_threads
            and permissions.send_messages_in_threads
            else "promotion_diagnose_grant_threads"
        ),
    )
    moderator_permissions = channel.permissions_for(moderator) if moderator else None
    yield (
        "promotion_diagnose_moderator",
        (
            None
            if moderator_permissions
            and moderator_permissions.view_channel
            and moderator_permissions.read_message_history
            and moderator_permissions.manage_threads
            else "promotion_diagnose_grant_moderator"
        ),
    )
    yield (
        "promotion_diagnose_ping",
        (
            None
            if moderator and (moderator.mentionable or permissions.mention_everyone)
            else "promotion_diagnose_grant_ping"
        ),
    )


def safe_url(value):
    if not value:
        return True
    if any(c.isspace() or not c.isprintable() or c in "<>\\`" for c in value):
        return False
    try:
        parts = urlsplit(value)
        return bool(
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.username is None
            and parts.port != 0
        )
    except ValueError:
        return False


def safe_text(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value, ignore_links=False))


class PromotionForm(discord.ui.Modal):
    def __init__(self, service):
        self.service = service
        t = service.bot.t
        super().__init__(title=t("promotion_fill"), timeout=300)
        self.name = discord.ui.TextInput(label=t("promotion_name"), max_length=100)
        self.description = discord.ui.TextInput(
            label=t("promotion_description"), style=discord.TextStyle.paragraph, max_length=500
        )
        self.link = discord.ui.TextInput(label=t("promotion_link"), max_length=400, required=False)
        for field in (self.name, self.description, self.link):
            self.add_item(field)

    async def on_submit(self, interaction):
        await self.service.submit(
            interaction,
            (self.name.value.strip(), self.description.value.strip(), self.link.value.strip()),
        )


class RefusalForm(discord.ui.Modal):
    def __init__(self, service, message):
        self.service = service
        self.message = message
        t = service.bot.t
        super().__init__(title=t("promotion_refuse"), timeout=300)
        self.reason = discord.ui.TextInput(
            label=t("promotion_reason"), style=discord.TextStyle.paragraph, max_length=400
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction):
        await self.service.decide(interaction, self.message, "refused", self.reason.value.strip())


class PromotionDecisionView(discord.ui.View):
    def __init__(self, service, *, retry_archive=False):
        super().__init__(timeout=None)
        self.service = service
        t = service.bot.t
        if not retry_archive:
            accept = discord.ui.Button(
                label=t("promotion_accept"),
                custom_id="wot:promotion-accept:v1",
                style=discord.ButtonStyle.success,
            )
            accept.callback = self.accept
            self.add_item(accept)
        # The persistent refusal handler resumes a saved refusal without asking for a reason.
        refuse = discord.ui.Button(
            label=t("promotion_retry_archive" if retry_archive else "promotion_refuse"),
            custom_id="wot:promotion-refuse:v1",
            style=discord.ButtonStyle.secondary if retry_archive else discord.ButtonStyle.danger,
        )
        refuse.callback = self.refuse
        self.add_item(refuse)

    async def accept(self, interaction):
        await self.service.decide(interaction, interaction.message, "accepted")

    async def refuse(self, interaction):
        await self.service.ask_reason(interaction)


class Promotions:
    def __init__(self, bot):
        self.bot = bot
        self.store = PromotionStore(bot.store.db)
        self.locks = WeakValueDictionary()

    def member_lock(self, member_id):
        return self.locks.setdefault(member_id, asyncio.Lock())

    async def respond(self, interaction, key, *, followup=False, **values):
        target = interaction.followup.send if followup else interaction.response.send_message
        await target(self.bot.t(key).format(**values), ephemeral=True)

    def availability_error(self, interaction):
        if interaction.guild_id != self.bot.config.guild_id:
            return "wrong_server"
        if not getattr(self.bot.config, "promotions_enabled", False):
            log.warning("Promotion requests disabled: promotion_diagnose_partial")
            return "promotion_unavailable"
        return None

    def has_player_role(self, member):
        return any(role.id == self.bot.config.role_id for role in member.roles)

    def member_error(self, interaction):
        if error := self.availability_error(interaction):
            return error
        if not self.has_player_role(interaction.user):
            return "promotion_player_required"
        return None

    async def start(self, interaction):
        if error := self.member_error(interaction):
            return await self.respond(interaction, error)
        if self.store.open_request(interaction.guild_id, interaction.user.id):
            return await self.submit(interaction)
        view = discord.ui.View(timeout=300)
        button = discord.ui.Button(
            label=self.bot.t("promotion_fill"), style=discord.ButtonStyle.primary
        )
        button.callback = self.show_form
        view.add_item(button)
        await interaction.response.send_message(
            self.bot.t("promotion_instructions"), view=view, ephemeral=True
        )

    async def show_form(self, interaction):
        if error := self.member_error(interaction):
            return await self.respond(interaction, error)
        if self.store.open_request(interaction.guild_id, interaction.user.id):
            return await self.submit(interaction)
        await interaction.response.send_modal(PromotionForm(self))

    async def submit(self, interaction, fields=None):
        if error := self.member_error(interaction):
            return await self.respond(interaction, error)
        if fields is not None:
            title, description, url = fields
            if not title or not description or not safe_url(url):
                return await self.respond(interaction, "promotion_invalid_form")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.member_lock(interaction.user.id):
            try:
                key, values = await self.open_request(interaction, fields)
            except IO_ERRORS as exc:
                log.warning(
                    "Promotion submission failed (%s, %s)",
                    type(exc).__name__,
                    getattr(exc, "code", None),
                )
                key, values = "promotion_submit_failed", {}
        await self.respond(interaction, key, followup=True, **values)

    async def open_request(self, interaction, fields):
        guild = interaction.guild
        member = interaction.user
        config = self.bot.config
        row = self.store.open_request(guild.id, member.id)
        thread = None
        if row and row["thread_id"]:
            try:
                thread = await guild.fetch_channel(row["thread_id"])
            except discord.NotFound:
                self.store.close(row["id"])
                row = None
            else:
                if row["decision"] == "refused" and row["published"]:
                    # The bot may have stopped after removing the buttons but before archiving.
                    message = thread.get_partial_message(row["message_id"])
                    if not await self.finish_refusal(thread, message, row):
                        return "promotion_submit_failed", {}
                    row = None
                    thread = None
        if row is None and fields is None:
            return "promotion_start_again", {}

        channel_id = row["channel_id"] if row else config.promotion_channel_id
        try:
            parent = await promotion_parent(guild, channel_id)
        except discord.NotFound:
            if row and thread is None and channel_id != config.promotion_channel_id:
                self.store.close(row["id"])
                return "promotion_start_again", {}
            parent = None
        except discord.Forbidden:
            log.warning("Promotion channel %s: promotion_diagnose_grant_access", channel_id)
            return "promotion_unavailable", {}
        if not parent_is_text(parent):
            log.warning("Promotion channel %s: promotion_diagnose_text_channel", channel_id)
            return "promotion_unavailable", {}

        replacing_message = thread is not None and row["message_id"] is not None
        if replacing_message:
            if not await self.can_read_thread(thread, parent, member):
                return "promotion_thread_access_lost", {}
            try:
                await thread.fetch_message(row["message_id"])
            except discord.NotFound:
                pass
            else:
                return "promotion_existing", {"url": thread.jump_url}
        # Contributor hierarchy and Manage Roles are checked when accepting the request.
        if guild.me is None:
            return "not_ready", {}
        if not replacing_message:
            problem = contributor_problem(guild, config, check_grant=False)
            if problem:
                log.warning("Promotion contributor role: %s", problem)
                return "promotion_unavailable", {}
        moderator = guild.get_role(config.moderator_role_id)
        for _, error in channel_checks(parent, guild.me, moderator):
            if error:
                log.warning("Promotion channel %s: %s", channel_id, error)
                return "promotion_unavailable", {}
        member_permissions = parent.permissions_for(member)
        if not member_permissions.view_channel or not member_permissions.read_message_history:
            return "promotion_no_channel_access", {}

        created = False
        if row is None:
            row, created = self.store.reserve(
                interaction.id, guild.id, member.id, channel_id, *fields
            )
            if row is None:
                return "promotion_start_again", {}
        if thread is None:
            if row["thread_id"]:
                thread = await guild.fetch_channel(row["thread_id"])
            else:
                thread = await self.find_or_create_thread(guild, parent, row["id"], created)
                self.store.save_thread(row["id"], thread.id)
        # Recover a successful send when the response or the process was lost.
        message = None if created else await self.find_message(thread, row["id"])
        recovered = message is not None
        if message is None:
            if thread.archived:
                thread = await thread.edit(archived=False)
            if not replacing_message:
                await thread.add_user(member)
            view = PromotionDecisionView(self)
            # setup_hook registers these IDs globally. The outgoing view only
            # renders the components; it needs no per-message listener.
            view.stop()
            message = await thread.send(
                None if replacing_message else moderator.mention,
                embed=self.summary(row),
                view=view,
                allowed_mentions=discord.AllowedMentions.none()
                if replacing_message
                else discord.AllowedMentions(
                    everyone=False, users=False, roles=[moderator], replied_user=False
                ),
                nonce=f"pc:{row['message_id']}" if replacing_message else f"ps:{row['id']}",
            )
        self.store.save_message(row["id"], message.id)
        if (
            recovered
            and not replacing_message
            and not await self.can_read_thread(thread, parent, member)
        ):
            return "promotion_thread_access_lost", {}
        return "promotion_submitted", {"url": thread.jump_url}

    async def can_read_thread(self, thread, parent, member):
        permissions = parent.permissions_for(member)
        if not (permissions.view_channel and permissions.read_message_history):
            return False
        if permissions.manage_threads:
            return True
        try:
            await thread.fetch_member(member.id)
        except discord.NotFound:
            return False
        return True

    async def find_or_create_thread(self, guild, parent, request_id, created):
        name = f"promotion-{request_id}"
        if not created:
            # The create endpoint has no idempotency key. Match the bot's own
            # private thread by its stable request number on a retry.
            def matches(thread):
                return (
                    thread.name == name
                    and thread.parent_id == parent.id
                    and thread.type == discord.ChannelType.private_thread
                    and thread.owner_id == self.bot.user.id
                )

            for thread in await guild.active_threads():
                if matches(thread):
                    return thread
            submitted_at = discord.utils.snowflake_time(request_id)
            async for thread in parent.archived_threads(private=True, limit=None):
                if thread.archive_timestamp < submitted_at:
                    break
                if matches(thread):
                    return thread
        return await parent.create_thread(
            name=name, type=discord.ChannelType.private_thread, invitable=False
        )

    async def find_message(self, thread, request_id, *, result=False):
        async for message in thread.history(limit=None):
            if (
                message.author.id == self.bot.user.id
                and message.embeds
                and message.embeds[0].footer.text == f"#{request_id}"
                and (message.embeds[0].title is None) == result
            ):
                return message
        return None

    def summary(self, row):
        t = self.bot.t
        embed = discord.Embed(
            title=t("promotion_summary"),
            description=t("promotion_applicant").format(member=row["member_id"]),
        )
        embed.add_field(name=t("promotion_name"), value=safe_text(row["title"]), inline=False)
        embed.add_field(
            name=t("promotion_description"), value=safe_text(row["description"]), inline=False
        )
        if row["url"]:
            embed.add_field(name=t("promotion_link"), value=f"<{row['url']}>", inline=False)
        return embed.set_footer(text=f"#{row['id']}")

    def moderator_request(self, interaction, message):
        error = self.availability_error(interaction)
        if error:
            return None, error
        role_id = self.bot.config.moderator_role_id
        if role_id not in {role.id for role in interaction.user.roles}:
            return None, "promotion_mod_only"
        row = self.store.for_thread(interaction.guild_id, interaction.channel_id)
        if row is None or message is None or row["message_id"] != message.id or row["closed"]:
            return None, "promotion_closed"
        return row, None

    async def ask_reason(self, interaction):
        message = interaction.message
        row, error = self.moderator_request(interaction, message)
        if error:
            return await self.respond(interaction, error)
        if row["decision"] == "accepted":
            return await self.respond(interaction, "promotion_other_decision")
        if row["decision"] == "refused":
            return await self.decide(interaction, message, "refused", row["reason"])
        await interaction.response.send_modal(RefusalForm(self, message))

    async def decide(self, interaction, message, decision, reason=None):
        row, error = self.moderator_request(interaction, message)
        if error:
            return await self.respond(interaction, error)
        if decision == "refused" and not reason:
            return await self.respond(interaction, "promotion_reason_required")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.member_lock(row["member_id"]):
            answer = await self.apply_decision(interaction, message, decision, reason)
        await self.respond(interaction, answer, followup=True)

    async def apply_decision(self, interaction, message, decision, reason):
        row, error = self.moderator_request(interaction, message)
        if error:
            return error
        fresh = self.store.choose(row["id"], decision, interaction.user.id, reason)
        row = self.store.for_thread(interaction.guild_id, interaction.channel_id)
        if row["decision"] != decision:
            return "promotion_other_decision"

        if decision == "accepted" and not row["role_granted"]:
            try:
                error = await self.grant_role(interaction.guild, row["member_id"])
            except IO_ERRORS as exc:
                log.warning(
                    "Contributor role update could not be confirmed (%s, %s)",
                    type(exc).__name__,
                    getattr(exc, "code", None),
                )
                return "promotion_role_failed"
            if error:
                self.store.reset_acceptance(row["id"])
                return error
            self.store.mark_granted(row["id"])

        try:
            return await self.publish_decision(interaction, message, row, fresh)
        except IO_ERRORS as exc:
            log.warning(
                "Promotion decision could not be published (%s, %s)",
                type(exc).__name__,
                getattr(exc, "code", None),
            )
            return "promotion_decision_retry"

    async def grant_role(self, guild, member_id):
        config = self.bot.config
        role_id = config.contributor_role_id
        member = await guild.fetch_member(member_id)
        if any(role.id == role_id for role in member.roles):
            return None
        if not self.has_player_role(member):
            return "promotion_applicant_player_required"
        if contributor_problem(guild, config):
            return "promotion_role_failed"
        try:
            await member.add_roles(guild.get_role(role_id), reason="Promotion request accepted")
        except discord.HTTPException as exc:
            if not 400 <= exc.status < 500:
                raise
            # discord.py can retry an ambiguous response internally before
            # returning a 4xx. Check the actual role before allowing refusal.
            member = await guild.fetch_member(member_id)
            if not any(role.id == role_id for role in member.roles):
                return "promotion_role_failed"
        return None

    async def publish_decision(self, interaction, message, row, fresh):
        t = self.bot.t
        refused = row["decision"] == "refused"
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            thread = await interaction.guild.fetch_channel(row["thread_id"])
        if not row["published"]:
            if thread.archived:
                thread = await thread.edit(archived=False)
            outcome = (
                t("promotion_refused_notice").format(reason=safe_text(row["reason"]))
                if refused
                else t("promotion_accepted_notice")
            )
            if fresh or await self.find_message(thread, row["id"], result=True) is None:
                await thread.send(
                    f"<@{row['member_id']}>",
                    embed=discord.Embed(description=outcome).set_footer(text=f"#{row['id']}"),
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False,
                        users=[discord.Object(id=row["member_id"])],
                        roles=False,
                        replied_user=False,
                    ),
                    nonce=f"pr:{row['id']}",
                )
            self.store.mark_published(row["id"])
        if refused:
            if await self.finish_refusal(thread, message, row):
                return "promotion_refused_done"
            return "promotion_archive_failed"

        self.store.close(row["id"])
        await self.remove_buttons(message, row)
        return "promotion_accepted_done"

    async def remove_buttons(self, message, row):
        try:
            await message.edit(view=None)
        except IO_ERRORS:
            log.warning("Could not remove buttons from promotion %s", row["id"])

    async def finish_refusal(self, thread, message, row):
        if thread.archived and thread.locked:
            self.store.close(row["id"])
            return True
        if thread.archived:
            thread = await thread.edit(archived=False)
        await self.remove_buttons(message, row)
        try:
            await thread.edit(locked=True, archived=True)
        except IO_ERRORS:
            log.warning("Could not archive refused promotion %s", row["id"])
            retry = PromotionDecisionView(self, retry_archive=True)
            retry.stop()
            try:
                await message.edit(view=retry)
            except IO_ERRORS:
                log.warning("Could not restore archive retry for promotion %s", row["id"])
            return False
        self.store.close(row["id"])
        return True
