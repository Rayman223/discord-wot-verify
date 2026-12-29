import asyncio
import logging
import re
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from .admin import register_admin_commands
from .audit import AuditJournal
from .birthdays import Birthdays
from .contacts import register_contacts_command
from .i18n import t
from .nicknames import display_name, nickname_limit, without_birthday_candles, without_managed_tag
from .notices import VerificationNotices
from .openid import OpenID
from .profile import register_profile_command
from .promotions import PromotionDecisionView, Promotions
from .reports import diagnose_report, status_report
from .role_removal import request_role_removal
from .security import States
from .store import Store
from .wargaming import CONTACT_RANKS, Wargaming

log = logging.getLogger(__name__)
DISCORD_IO_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)


class SyncReview(ValueError):
    """Expected restriction with a public translation key and a fixed diagnostic code."""

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


class LoginView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot
        button = discord.ui.Button(
            label=self.bot.t("login_button"),
            custom_id="wot:verify:v1",
            style=discord.ButtonStyle.primary,
        )
        button.callback = self.login
        self.add_item(button)
        contact = discord.ui.Button(
            label=self.bot.t("clan_button"),
            custom_id="wot:clan-contact:v1",
            style=discord.ButtonStyle.secondary,
        )
        contact.callback = self.clan_contact
        self.add_item(contact)
        remove = discord.ui.Button(
            label=self.bot.t("remove_role_button"),
            custom_id="wot:remove-role:v1",
            style=discord.ButtonStyle.danger,
        )
        remove.callback = self.remove_role
        self.add_item(remove)
        if getattr(bot.config, "promotions_enabled", False):
            promotion = discord.ui.Button(
                label=bot.t("promotion_button"),
                custom_id="wot:promotion:v1",
                style=discord.ButtonStyle.secondary,
            )
            promotion.callback = bot.promotions.start
            self.add_item(promotion)

    async def remove_role(self, interaction):
        await request_role_removal(self.bot, interaction)

    async def clan_contact(self, interaction):
        await interaction.response.defer(ephemeral=True)
        if interaction.guild_id != self.bot.config.guild_id:
            return await interaction.followup.send(self.bot.t("wrong_server"), ephemeral=True)
        try:
            async with self.bot.lock:
                skipped = await self.bot.claim_contact(
                    interaction.user.id, channel_id=getattr(interaction, "channel_id", 0)
                )
            message = self.bot.t("clan_success_unchanged" if skipped else "clan_success")
        except ValueError as exc:
            message = self.bot.t(str(exc))
        except DISCORD_IO_ERRORS:
            message = self.bot.t("clan_discord_error")
        await interaction.followup.send(message, ephemeral=True)

    async def login(self, interaction):
        if interaction.guild_id != self.bot.config.guild_id:
            return await interaction.response.send_message(
                self.bot.t("wrong_server"), ephemeral=True
            )
        if not self.bot.is_ready():
            return await interaction.response.send_message(self.bot.t("not_ready"), ephemeral=True)
        state = self.bot.states.issue(interaction.user.id, interaction.channel_id)
        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(
                label=self.bot.t("login_button"),
                url=f"{self.bot.config.public_url}/login?state={state}",
            )
        )
        await interaction.response.send_message(
            self.bot.t("login_prompt"), view=view, ephemeral=True
        )


class VerifyBot(discord.Client):
    def __init__(self, config):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.config = config
        self.store = Store(config.database)
        self.promotions = Promotions(self)
        self.audit = AuditJournal(self)
        self.notices = VerificationNotices(self)
        self.birthdays = Birthdays(self)
        self.states = States(config.state_secret, config.guild_id, self.store)
        self.lock = asyncio.Lock()
        self.tree = app_commands.CommandTree(self)
        self.runner = None
        self.register_commands()
        register_contacts_command(self)
        register_profile_command(self)
        register_admin_commands(self)

    def t(self, key):
        return t(key, getattr(self.config, "locale", "en"))

    async def setup_hook(self):
        from aiohttp import web

        from .web import application

        self.session = aiohttp.ClientSession()
        self.wg = Wargaming(self.session, self.config.wg_app_id, self.config.region)
        self.openid = OpenID(self.session, self.config.public_url, self.config.region, self.store)
        self.add_view(LoginView(self))
        self.add_view(PromotionDecisionView(self.promotions))
        self.runner = web.AppRunner(application(self), access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", self.config.port).start()
        guild = discord.Object(id=self.config.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self.daily_sync.start()
        self.birthday_dates.start()
        self.birthday_jobs.start()

    async def close(self):
        for loop in (self.daily_sync, self.birthday_dates, self.birthday_jobs):
            loop.cancel()
        for loop in (self.daily_sync, self.birthday_dates, self.birthday_jobs):
            task = loop.get_task()
            if task:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self.runner:
            await self.runner.cleanup()
        if hasattr(self, "session"):
            await self.session.close()
        self.store.close()
        await super().close()

    async def member(self, discord_id):
        guild = self.get_guild(self.config.guild_id)
        if guild is None:
            raise ValueError("not_ready")
        return await guild.fetch_member(discord_id)

    def role(self, member):
        role = member.guild.get_role(self.config.role_id)
        if role is None or role.is_default() or role.managed or role.permissions.administrator:
            raise ValueError("discord_error")
        return role

    async def sync(self, row):
        discord_id = row["discord_id"]
        step = "member"
        try:
            member = await self.member(discord_id)
            step = "wg_nickname"
            if row["region"] != self.config.region:
                raise ValueError("wg_error")
            nickname = await self.wg.nickname(row["account_id"])
            suffix = ""
            if self.store.contact(discord_id) and any(
                role.id == getattr(self.config, "clan_role_id", 0) for role in member.roles
            ):
                step = "wg_clan"
                tagged = await self.contact_nickname(row, nickname)
                suffix = tagged[len(nickname) :]
                # Later Discord failures are independent of this successful WG check.
                self.store.record_verified_contact(discord_id)

            step = "player_role"
            role = self.role(member)
            if not any(r.id == self.config.role_id for r in getattr(member, "roles", ())):
                await member.add_roles(role, reason="Wargaming account verification")
            step = "visitor_role"
            await self.sync_visitor_role(member, player=True)
            step = "nickname"
            return await self.sync_nickname(row, member, nickname, suffix)
        except SyncReview as exc:
            changed = self.store.record_clan_review(discord_id, exc.reason)
            if changed:
                log.info("Sync limited: member=%s reason=%s", discord_id, exc.reason)
                event = "clan_name_long" if exc.reason == "clan_name_long" else "clan_review"
                await self.audit.emit(event, discord_id)
            raise
        except (*DISCORD_IO_ERRORS, ValueError) as exc:
            if step == "member" and isinstance(exc, discord.NotFound) and exc.code in (0, 10007):
                self.store.clear_sync_failures(discord_id)
                log.debug("Sync skipped: member=%s reason=absent", discord_id)
                raise
            # Exception text can contain service responses or credentials.
            log.warning(
                "Sync failed: member=%s step=%s error=%s status=%s code=%s",
                discord_id,
                step,
                type(exc).__name__,
                exc.status if isinstance(exc, discord.HTTPException) else None,
                exc.code
                if isinstance(exc, discord.HTTPException) and type(exc.code) is int
                else None,
            )
            if self.store.sync_failure_notice(discord_id, int(time.time()), step):
                await self.audit.emit("sync_failed", discord_id)
            if step == "nickname" and isinstance(exc, DISCORD_IO_ERRORS):
                key = "nickname_blocked" if isinstance(exc, discord.Forbidden) else "nickname_error"
                raise ValueError(key) from None
            raise

    async def sync_visitor_role(self, member, *, player):
        role_id = getattr(self.config, "visitor_role_id", 0)
        if not role_id:
            return
        role = member.guild.get_role(role_id)
        if (
            role is None
            or role.is_default()
            or role.managed
            or role.permissions.administrator
            or role_id in {self.config.role_id, getattr(self.config, "clan_role_id", 0)}
        ):
            raise ValueError("discord_error")
        has_visitor = any(current.id == role_id for current in member.roles)
        if player and has_visitor:
            await member.remove_roles(role, reason="Player role replaces visitor role")
        elif not player and not has_visitor:
            await member.add_roles(role, reason="Visitor role restored after player role removal")

    def nickname_update(self, row, member, base, suffix):
        protected = nickname_limit(member)
        skipped = bool(protected) and without_birthday_candles(display_name(member)) != base
        if suffix:
            if skipped:
                self.store.skip_contact_tag(member.id)
            else:
                # Track possible writes before Discord I/O, including ambiguous timeouts.
                self.store.remember_tag(member.id, suffix)
        if protected:
            return None, skipped
        target = self.birthdays.prepare_nickname(row, base, current=member.nick)
        current = display_name(member)
        # Never create a server nickname just to strip personal candles.
        if not self.birthdays.enabled or (member.nick is None and target == base):
            current = without_birthday_candles(current)
        return (target if current != target else None), False

    async def sync_nickname(self, row, member, nickname, suffix):
        await self.birthdays.collect([row])
        target, skipped = self.nickname_update(row, member, nickname + suffix, suffix)
        try:
            if target is not None:
                await member.edit(nick=target, reason="Wargaming nickname synchronization")
        except DISCORD_IO_ERRORS:
            await self.notices.send(row, nickname_pending=True)
            if suffix:
                await self.notices.send(
                    row, contact=True, nickname_pending=True, clan_tag=suffix[2:-1]
                )
            raise
        if not skipped:
            if suffix:
                self.store.confirm_tag(member.id, suffix)
            else:
                self.store.clear_tags(member.id)
        self.store.mark_synced(member.id, nickname + suffix)
        await self.notices.send(row)
        if suffix:
            await self.notices.send(row, contact=True, clan_tag=suffix[2:-1])
        return skipped

    def contact_role(self, member):
        role_id = getattr(self.config, "clan_role_id", 0)
        if not role_id:
            raise ValueError("clan_disabled")
        role = member.guild.get_role(role_id)
        if (
            role is None
            or role.is_default()
            or role.managed
            or role.permissions.administrator
            or role.id == self.config.role_id
        ):
            raise ValueError("clan_discord_error")
        return role

    async def contact_nickname(self, row, nickname):
        membership = await self.wg.clan_membership(row["account_id"])
        contact = self.store.contact(row["discord_id"])
        if membership is None or (
            contact and (contact["region"], contact["clan_id"]) != (row["region"], membership[0])
        ):
            raise SyncReview("clan_review", "clan_changed")
        if membership[1] not in CONTACT_RANKS:
            raise SyncReview("clan_review", "rank_lost")
        result = f"{nickname} [{membership[2]}]"
        if len(result) > 32:
            raise SyncReview("clan_name_long", "clan_name_long")
        return result

    async def claim_contact(self, discord_id, *, channel_id=0):
        # Caller holds the shared lock across lookup, reservation and Discord updates.
        if not self.is_ready():
            raise ValueError("not_ready")
        if not getattr(self.config, "clan_role_id", 0):
            raise ValueError("clan_disabled")
        row = self.store.get(discord_id)
        if row is None:
            raise ValueError("clan_not_linked")
        if row["region"] != self.config.region:
            raise ValueError("wg_error")
        membership = await self.wg.clan_membership(row["account_id"])
        if membership is None or membership[1] not in CONTACT_RANKS:
            raise ValueError("clan_ineligible")
        current = self.store.contact(discord_id)
        if current and (current["region"], current["clan_id"]) != (row["region"], membership[0]):
            raise ValueError("clan_review")
        nickname = await self.wg.nickname(row["account_id"])
        suffix = f" [{membership[2]}]"
        nickname += suffix
        if len(nickname) > 32:
            raise ValueError("clan_name_long")
        member = await self.member(discord_id)
        if not any(role.id == self.config.role_id for role in member.roles):
            raise ValueError("clan_player_required")
        role = self.contact_role(member)
        self.store.reserve_contact(discord_id, row["region"], membership[0])
        self.store.record_verified_contact(discord_id)
        if current is None:
            # A timeout can leave the role assigned before we attempt any nickname edit.
            self.store.skip_contact_tag(discord_id)
        try:
            await member.add_roles(role, reason="Verified clan contact")
        except discord.Forbidden:
            if current is None:
                self.store.release_contact(discord_id)
            raise
        # On timeout/unknown Discord result, keep the reservation to prevent duplicates.
        self.store.queue_contact_notice(
            discord_id, row["region"], row["account_id"], membership[0], membership[2], channel_id
        )
        if current is None:
            await self.audit.emit("contact_added", discord_id)
        try:
            target, skipped = self.nickname_update(row, member, nickname, suffix)
            if target is not None:
                await member.edit(nick=target, reason="Clan contact nickname")
        except DISCORD_IO_ERRORS:
            await self.notices.send(row, contact=True, nickname_pending=True)
            raise ValueError("clan_nickname_error") from None
        if not skipped:
            self.store.confirm_tag(discord_id, suffix)
        await self.notices.send(row, contact=True)
        return skipped

    async def remove_contact(self, discord_id, member=None, *, was_contact=False):
        contact = self.store.contact(discord_id)
        if (
            not getattr(self.config, "clan_role_id", 0)
            and not contact
            and not self.store.contact_tags(discord_id)
        ):
            return True
        if member is None:
            try:
                member = await self.member(discord_id)
            except discord.NotFound:
                member = None
        if member:
            role_id = getattr(self.config, "clan_role_id", 0)
            has_role = any(role.id == role_id for role in member.roles)
            # Support contacts created before tag tracking, but never infer a tag
            # from the nickname of someone who is not a contact.
            if (
                (has_role or (was_contact and contact is not None))
                and not self.store.contact_tags(discord_id)
                and discord_id not in self.store.skipped_contact_tags()
                and member.nick
            ):
                suffix = re.search(
                    r" \[[A-Za-z0-9_-]{2,5}\]$", without_birthday_candles(member.nick)
                )
                if suffix:
                    self.store.remember_tag(discord_id, suffix[0])
            if has_role:
                await member.remove_roles(self.contact_role(member), reason="Clan contact removed")
        self.store.release_contact(discord_id)
        if contact or (member and has_role):
            await self.audit.emit("contact_removed", discord_id)
        # A confirmed tag can come from the global display name without a server nickname.
        current = display_name(member) if member else None
        if current:
            for suffix in self.store.contact_tags(discord_id):
                nickname = without_managed_tag(current, suffix)
                if nickname is not None:
                    if nickname_limit(member):
                        return False
                    try:
                        await member.edit(
                            nick=nickname or None,
                            reason="Clan contact tag removed",
                        )
                    except DISCORD_IO_ERRORS:
                        log.warning("Clan tag cleanup pending for Discord member %s", discord_id)
                        return False
                    break
        self.store.clear_tags(discord_id)
        return True

    async def on_member_update(self, before, after):
        if after.guild.id != self.config.guild_id:
            return
        role_id = getattr(self.config, "clan_role_id", 0)
        if (
            not role_id
            and not getattr(self.config, "visitor_role_id", 0)
            and not self.birthdays.enabled
            and self.birthdays.store.decoration(self.config.guild_id, after.id) is None
        ):
            return
        old = {role.id for role in before.roles}
        new = {role.id for role in after.roles}
        player_removed = self.config.role_id in old - new
        player_changed = self.config.role_id in old ^ new
        contact_removed = role_id in old - new
        if not player_changed and not contact_removed:
            return
        async with self.lock:
            try:
                # Gateway events may be queued: never act on a stale member snapshot.
                member = await self.member(after.id)
                roles = {role.id for role in member.roles}
                if player_changed:
                    try:
                        await self.sync_visitor_role(member, player=self.config.role_id in roles)
                    except (*DISCORD_IO_ERRORS, ValueError):
                        log.warning("Visitor role update failed for Discord member %s", after.id)
                if (
                    player_removed
                    and self.config.role_id not in roles
                    and (role_id in old or self.store.contact(after.id))
                ) or (contact_removed and role_id not in roles):
                    await self.remove_contact(after.id, member, was_contact=role_id in old)
                if player_changed and self.config.role_id not in roles:
                    try:
                        await self.birthdays.cleanup(member, refresh=True)
                    except DISCORD_IO_ERRORS:
                        log.warning("Birthday cleanup pending for Discord member %s", after.id)
            except discord.NotFound:
                # A queued player-addition event may outlive the member's stay.
                # Departure alone must not free an existing clan reservation.
                if player_removed or contact_removed:
                    self.store.release_contact(after.id)
            except (*DISCORD_IO_ERRORS, ValueError):
                log.warning("Clan contact cleanup failed for Discord member %s", after.id)

    async def remove(self, discord_id):
        # Keep the link on permission/network failures so an administrator can retry.
        linked = self.store.get(discord_id) is not None
        try:
            member = await self.member(discord_id)
        except discord.NotFound:
            member = None
        cleaned = True
        if member:
            cleaned = await self.remove_contact(discord_id, member)
            await member.remove_roles(self.role(member), reason="Wargaming account unlinked")
            await self.sync_visitor_role(member, player=False)
            try:
                candles_removed = await self.birthdays.cleanup(member, refresh=True)
                cleaned = cleaned and candles_removed
            except DISCORD_IO_ERRORS:
                cleaned = False
                log.warning("Birthday cleanup pending for Discord member %s", discord_id)
        else:
            self.store.clear_tags(discord_id)
        self.store.unlink(discord_id)
        if linked:
            await self.audit.emit("unlinked", discord_id)
        return cleaned

    async def on_member_join(self, member):
        if member.guild.id != self.config.guild_id:
            return
        async with self.lock:
            if not self.store.get(member.id):
                return
            try:
                await member.add_roles(self.role(member), reason="Restore verified player role")
            except (*DISCORD_IO_ERRORS, ValueError):
                log.warning("Could not restore role for Discord member %s", member.id)
                return
            try:
                await self.sync_visitor_role(member, player=True)
            except (*DISCORD_IO_ERRORS, ValueError):
                log.warning(
                    "Visitor role cleanup failed on rejoin for Discord member %s", member.id
                )
            try:
                await member.send(self.t("rejoined"))
            except discord.HTTPException:
                pass

    async def changed_nicknames(self, rows):
        # The full sync already checks every overdue link. Batch the remaining EU accounts.
        if not rows:
            return []
        names = await self.wg.nicknames([row["account_id"] for row in rows])
        if len(names) < len(rows):
            log.warning("Daily nickname check incomplete: %s/%s accounts", len(names), len(rows))
        guild = self.get_guild(self.config.guild_id)
        skipped_tags = self.store.skipped_contact_tags()
        changed = []
        for row in rows:
            nickname = names.get(row["account_id"])
            if nickname is None:
                continue
            member = guild.get_member(row["discord_id"]) if guild else None
            # Stored contact names can include a tag. Recheck the clan in sync().
            if nickname != row["nickname"].partition(" [")[0] or (
                member
                and not nickname_limit(member)
                and (
                    without_birthday_candles(display_name(member)) != row["nickname"]
                    or (
                        member.id in skipped_tags
                        and any(role.id == self.config.clan_role_id for role in member.roles)
                    )
                )
            ):
                changed.append(row)
        return changed

    @tasks.loop(hours=24)
    async def daily_sync(self):
        due, recent = self.store.sync_batches(self.config.region)
        changed = await self.changed_nicknames(recent)
        log.info("Daily sync: scheduled=%s nickname_changes=%s", len(due), len(changed))
        for row in due + changed:
            async with self.lock:
                # A command may have unlinked, replaced or refreshed this account during lookup.
                current = self.store.get(row["discord_id"])
                if current != row:
                    continue
                try:
                    # Re-read WG by immutable ID and fetch the actual member before writing.
                    await self.sync(current)
                except (*DISCORD_IO_ERRORS, ValueError):
                    # sync() already records the outcome for all entry points.
                    pass
            await asyncio.sleep(1)

    @daily_sync.before_loop
    async def before_daily(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=15)
    async def birthday_dates(self):
        rows = self.store.db.execute("SELECT * FROM links ORDER BY discord_id").fetchall()
        await self.birthdays.collect(rows)

    @tasks.loop(minutes=1)
    async def birthday_jobs(self):
        await self.birthdays.tick()

    @birthday_dates.before_loop
    @birthday_jobs.before_loop
    async def before_birthdays(self):
        await self.wait_until_ready()

    def register_commands(self):
        async def check(interaction):
            if interaction.guild_id != self.config.guild_id:
                raise app_commands.CheckFailure(self.t("wrong_server"))
            return True

        self.tree.interaction_check = check

        @self.tree.command(description=self.t("command_status"))
        @app_commands.guild_only()
        @app_commands.checks.cooldown(1, 30, key=lambda i: i.user.id)
        async def status(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True)
            report = await status_report(self, interaction.user.id)
            await interaction.followup.send(embed=report, ephemeral=True)

        @self.tree.command(description=self.t("command_admin_birthday_preview"))
        @app_commands.guild_only()
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        @app_commands.describe(
            years=self.t("birthday_preview_years"), member=self.t("birthday_preview_member")
        )
        async def admin_birthday_preview(
            interaction: discord.Interaction,
            years: app_commands.Range[int, 1, 100] = 14,
            member: discord.Member | None = None,
        ):
            if interaction.guild_id != self.config.guild_id:
                raise ValueError("wrong_server")
            await interaction.response.defer(ephemeral=False)
            target = member or interaction.user
            async with self.lock:
                external_candles, failed = await self.birthdays.preview(target.id, years)
                content = "\n".join(
                    (
                        self.t("birthday_preview_note"),
                        self.t("birthday_heading"),
                        self.birthdays.announcement_line(
                            target.id, years, external_candles=external_candles
                        ),
                    )
                )
                if failed:
                    content += "\n" + self.t("birthday_preview_nickname_failed")
                await interaction.followup.send(
                    content, ephemeral=False, allowed_mentions=discord.AllowedMentions.none()
                )

        @self.tree.command(description=self.t("command_diagnose"))
        @app_commands.guild_only()
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def diagnose(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True)
            report = await diagnose_report(self, interaction)
            await interaction.followup.send(embed=report, ephemeral=True)

        @self.tree.command(description=self.t("command_admin_contact_remove"))
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_roles=True)
        @app_commands.checks.has_permissions(manage_roles=True)
        async def admin_contact_remove(interaction: discord.Interaction, discord_id: str):
            await interaction.response.defer(ephemeral=True)
            if (
                not discord_id.isascii()
                or not discord_id.isdigit()
                or not 0 < int(discord_id) < 2**63
            ):
                raise ValueError("bad_target")
            async with self.lock:
                cleaned = await self.remove_contact(int(discord_id))
            await interaction.followup.send(
                self.t("clan_removed" if cleaned else "clan_tag_cleanup_error"), ephemeral=True
            )

        @self.tree.command(description=self.t("command_setup"))
        @app_commands.guild_only()
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def setup(interaction: discord.Interaction):
            from .panel import update_panel

            await interaction.response.defer(ephemeral=True)
            async with self.lock:
                message = await update_panel(self, interaction.channel, LoginView(self))
            await interaction.followup.send(message, ephemeral=True)

        @self.tree.command(description=self.t("command_resync"))
        @app_commands.guild_only()
        @app_commands.checks.cooldown(1, 60, key=lambda i: i.user.id)
        async def resync(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True)
            async with self.lock:
                row = self.store.get(interaction.user.id)
                if row is None:
                    raise ValueError("not_linked")
                skipped = await self.sync(row)
            await interaction.followup.send(
                self.t("synced_unchanged" if skipped else "synced"), ephemeral=True
            )

        @self.tree.command(description=self.t("command_unlink"))
        @app_commands.guild_only()
        async def unlink(interaction: discord.Interaction, confirm: bool = False):
            await interaction.response.defer(ephemeral=True)
            if not confirm:
                return await interaction.followup.send(self.t("confirm_unlink"), ephemeral=True)
            async with self.lock:
                cleaned = await self.remove(interaction.user.id)
            await interaction.followup.send(
                self.t("unlinked" if cleaned else "unlinked_tag_pending"), ephemeral=True
            )

        @self.tree.command(description=self.t("command_admin_unlink"))
        @app_commands.guild_only()
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def admin_unlink(
            interaction: discord.Interaction, discord_id: str = "", account_id: str = ""
        ):
            await interaction.response.defer(ephemeral=True)
            if bool(discord_id) == bool(account_id):
                raise ValueError("bad_target")
            raw = discord_id or account_id
            if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) < 2**63:
                raise ValueError("bad_target")
            async with self.lock:
                row = (
                    self.store.get(int(discord_id))
                    if discord_id
                    else self.store.by_account(self.config.region, int(account_id))
                )
                if row is None:
                    raise ValueError("not_linked")
                cleaned = await self.remove(row["discord_id"])
            await interaction.followup.send(
                self.t("unlinked" if cleaned else "unlinked_tag_pending"), ephemeral=True
            )

        @self.tree.error
        async def error(interaction, exc):
            original = getattr(exc, "original", exc)
            if isinstance(original, ValueError):
                message = self.t(str(original))
            elif isinstance(original, discord.HTTPException):
                message = self.t("discord_error")
            elif isinstance(original, app_commands.CommandOnCooldown):
                message = self.t("command_cooldown")
            elif isinstance(original, app_commands.CheckFailure):
                message = self.t("admin_only")
            else:
                message = self.t("error")
            if not isinstance(original, SyncReview):
                log.warning("Command failed: %s", type(original).__name__)
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
