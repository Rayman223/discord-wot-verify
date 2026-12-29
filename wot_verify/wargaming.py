import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from urllib.parse import urlsplit

import aiohttp

CONTACT_RANKS = frozenset(
    {"commander", "executive_officer", "personnel_officer", "recruitment_officer"}
)
log = logging.getLogger(__name__)
UNKNOWN = object()
BATCH_SIZE = 100


def public_timestamp(value):
    if type(value) is not int or not 0 < value <= time.time():
        return None
    try:
        datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return value


@dataclass(frozen=True)
class PlayerProfile:
    nickname: str
    created_at: int | None
    last_battle_time: int | None
    logout_at: int | None


@dataclass(frozen=True)
class ProfileMembership:
    clan_id: int
    tag: str
    role: str
    rank: str | None


@dataclass(frozen=True)
class ClanProfile:
    name: str
    members_count: int | None
    created_at: int | None
    leader_id: int | None
    leader_name: str | None
    emblem: str | None


class AccountLookup:
    """Operation-local WG snapshot; absent API data must remain unknown."""

    def __init__(self):
        self.searches = {}
        self.nicknames = {}
        self.clans = {}

    @staticmethod
    def known(value):
        if value is UNKNOWN:
            raise ValueError("wg_error")
        return value

    async def find_exact(self, nickname):
        if not valid_nickname(nickname):
            return None
        return self.known(self.searches.get(nickname.casefold(), UNKNOWN))

    async def nickname(self, account_id):
        return self.known(self.nicknames.get(account_id, UNKNOWN))

    async def clan_membership(self, account_id):
        return self.known(self.clans.get(account_id, UNKNOWN))


def valid_nickname(nickname):
    return isinstance(nickname, str) and re.fullmatch(r"[A-Za-z0-9_]{3,24}", nickname)


class RateLimited(Exception):
    pass


class Wargaming:
    def __init__(self, session, app_id, region):
        self.session, self.app_id, self.region = session, app_id, region
        self.base = f"https://api.worldoftanks.{region}/wot"
        # Shared by verification, commands, imports and periodic synchronization.
        self._rate_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(2)
        self._next_call = 0.0

    async def request(self, endpoint, *, data_type=dict, **params):
        for attempt in range(3):
            async with self._slots:
                async with self._rate_lock:
                    await asyncio.sleep(max(0, self._next_call - time.monotonic()))
                    self._next_call = time.monotonic() + 0.5
                try:
                    return await self._request_once(endpoint, data_type=data_type, **params)
                except RateLimited:
                    # Pause all callers, rather than retrying in a tight loop.
                    async with self._rate_lock:
                        self._next_call = max(self._next_call, time.monotonic() + 2**attempt)
                    log.warning("WG request throttled: attempt=%s", attempt + 1)
        raise ValueError("wg_error")

    async def _request_once(self, endpoint, *, data_type=dict, **params):
        try:
            async with self.session.post(
                f"{self.base}/{endpoint}/",
                data={"application_id": self.app_id, **params},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if getattr(response, "status", None) == 429:
                    raise RateLimited
                response.raise_for_status()
                payload = await response.json()
            if isinstance(payload, dict) and payload.get("status") == "error":
                error = payload.get("error")
                if isinstance(error, dict):
                    if error.get("message") in {
                        "REQUEST_LIMIT_EXCEEDED",
                        "REQUEST_LIMIT_EXCEEDED_PER_IP",
                        "REQUEST_LIMIT_EXCEEDED_PER_APPLICATION",
                    }:
                        raise RateLimited
                    # Only numeric codes are safe; never log URLs or API values.
                    code = error.get("code")
                    log.warning(
                        "WG API rejected request: code=%s", code if type(code) is int else "unknown"
                    )
            if (
                not isinstance(payload, dict)
                or payload.get("status") != "ok"
                or not isinstance(payload.get("data"), data_type)
            ):
                raise ValueError
            return payload["data"]
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError) as exc:
            # Never include the URL, response body or access token in exceptions/logs.
            log.warning("WG request failed: %s", type(exc).__name__)
            raise ValueError("wg_error") from None

    async def find_exact(self, nickname):
        """Look up one WoT account by its exact nickname, without guessing."""
        if not valid_nickname(nickname):
            return None
        data = await self.request(
            "account/list", data_type=list, search=nickname, type="exact", limit=100
        )
        matches = []
        for entry in data:
            if not isinstance(entry, dict):
                raise ValueError("wg_error")  # noqa: TRY004 - normalized API failure
            name, account_id = entry.get("nickname"), entry.get("account_id")
            if (
                not isinstance(name, str)
                or not 1 <= len(name) <= 24
                or type(account_id) is not int
                or not 0 < account_id < 2**63
            ):
                raise ValueError("wg_error")
            if name.casefold() == nickname.casefold():
                matches.append((account_id, name))
        if len(matches) > 1:
            raise ValueError("wg_error")
        return matches[0] if matches else None

    async def nickname(self, account_id):
        data = await self.request("account/info", account_id=str(account_id), fields="nickname")
        return self.parse_nickname(data, account_id)

    async def player_profile(self, account_id):
        data = await self.request(
            "account/info",
            account_id=str(account_id),
            fields="nickname,created_at,last_battle_time,logout_at",
        )
        nickname = self.parse_nickname(data, account_id)
        account = data[str(account_id)]
        return PlayerProfile(
            nickname,
            *(
                public_timestamp(account.get(key))
                for key in ("created_at", "last_battle_time", "logout_at")
            ),
        )

    async def profile_membership(self, account_id, locale):
        data = await self.request(
            "clans/accountinfo",
            account_id=str(account_id),
            language=locale,
            fields="clan.clan_id,clan.tag,role,role_i18n",
        )
        membership = self.parse_clan(data, account_id)
        if membership is None:
            return None
        clan_id, role, tag = membership
        rank = data[str(account_id)].get("role_i18n")
        if not isinstance(rank, str) or not 1 <= len(rank) <= 100:
            rank = None
        return ProfileMembership(clan_id, tag, role, rank)

    async def clan_profile(self, clan_id):
        data = await self.request(
            "clans/info",
            clan_id=str(clan_id),
            fields="name,members_count,created_at,leader_id,leader_name,emblems.x195",
        )
        clan = data.get(str(clan_id))
        if not isinstance(clan, dict):
            raise ValueError("wg_error")  # noqa: TRY004 - normalized API failure
        name = clan.get("name")
        if not isinstance(name, str) or not 1 <= len(name) <= 100:
            raise ValueError("wg_error")
        count = clan.get("members_count")
        if type(count) is not int or not 0 <= count < 2**31:
            count = None
        leader_id, leader_name = clan.get("leader_id"), clan.get("leader_name")
        if type(leader_id) is not int or not 0 < leader_id < 2**63:
            leader_id = None
        if not valid_nickname(leader_name):
            leader_name = None
        emblems = clan.get("emblems")
        sizes = emblems.get("x195") if isinstance(emblems, dict) else None
        emblem = sizes.get("portal") if isinstance(sizes, dict) else None
        try:
            url = urlsplit(emblem) if isinstance(emblem, str) else None
            if url is not None:
                # Accessing .port also rejects malformed or out-of-range ports.
                _ = url.port
            if (
                url is None
                or url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or len(emblem) > 2048
                or any(c.isspace() for c in emblem)
            ):
                emblem = None
        except ValueError:
            emblem = None
        return ClanProfile(
            name,
            count,
            public_timestamp(clan.get("created_at")),
            leader_id,
            leader_name,
            emblem,
        )

    async def creation_dates(self, account_ids):
        """Read public UTC timestamps in bounded batches using the shared limiter."""
        dates = {}
        for group in batched(dict.fromkeys(account_ids), BATCH_SIZE):
            try:
                data = await self.request(
                    "account/info", account_id=",".join(map(str, group)), fields="created_at"
                )
            except ValueError:
                continue
            for account_id in group:
                account = data.get(str(account_id))
                value = account.get("created_at") if isinstance(account, dict) else None
                if type(value) is not int or not 0 < value <= time.time():
                    continue
                try:
                    datetime.fromtimestamp(value, UTC)
                except (ValueError, OverflowError, OSError):
                    continue
                dates[account_id] = value
        return dates

    @staticmethod
    def parse_nickname(data, account_id):
        account = data.get(str(account_id))
        nickname = account.get("nickname") if isinstance(account, dict) else None
        if not isinstance(nickname, str) or not 1 <= len(nickname) <= 32:
            raise ValueError("wg_error")
        return nickname

    async def clan_membership(self, account_id):
        data = await self.request(
            "clans/accountinfo", account_id=str(account_id), fields="clan.clan_id,clan.tag,role"
        )
        return self.parse_clan(data, account_id)

    @staticmethod
    def parse_clan(data, account_id):
        if str(account_id) not in data:
            raise ValueError("wg_error")
        entry = data[str(account_id)]
        if entry is None:
            return None
        if not isinstance(entry, dict) or not isinstance(entry.get("role"), str):
            raise ValueError("wg_error")  # noqa: TRY004 - normalized external API failure
        clan = entry.get("clan")
        if not isinstance(clan, dict):
            raise ValueError("wg_error")  # noqa: TRY004 - normalized external API failure
        clan_id = clan.get("clan_id")
        if type(clan_id) is not int or not 0 < clan_id < 2**63:
            raise ValueError("wg_error")
        tag = clan.get("tag")
        if not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9_-]{2,5}", tag):
            raise ValueError("wg_error")
        return clan_id, entry["role"], tag

    async def nicknames(self, account_ids):
        """Return confirmed names keyed by the requested IDs, omitting unavailable entries."""
        names = {}
        for group in batched(dict.fromkeys(account_ids), BATCH_SIZE):
            try:
                data = await self.request(
                    "account/info", account_id=",".join(map(str, group)), fields="nickname"
                )
            except ValueError:
                continue
            for account_id in group:
                try:
                    names[account_id] = self.parse_nickname(data, account_id)
                except ValueError:
                    pass
        return names

    async def lookup(self, names, account_ids, *, clan_ids=()):
        """Group public lookups, with the same shared request limiter as single calls.

        https://developers.wargaming.net/reference/all/wot/account/list/
        https://developers.wargaming.net/reference/all/wot/clans/accountinfo/
        Each parameter list is limited to 100. Nothing is cached across operations.
        """
        result = AccountLookup()
        names = list(dict.fromkeys(name.casefold() for name in names if valid_nickname(name)))
        linked_ids = list(dict.fromkeys(account_ids))
        for group in batched(names, BATCH_SIZE):
            # A rejected/malformed batch is unavailable, never a negative search.
            result.searches.update(dict.fromkeys(group, UNKNOWN))
            try:
                data = await self.request(
                    "account/list", data_type=list, search=",".join(group), type="exact", limit=100
                )
                matches = dict.fromkeys(group)
                for entry in data:
                    if not isinstance(entry, dict):
                        raise ValueError("wg_error")  # noqa: TRY004
                    name, account_id = entry.get("nickname"), entry.get("account_id")
                    if (
                        not valid_nickname(name)
                        or type(account_id) is not int
                        or not 0 < account_id < 2**63
                    ):
                        raise ValueError("wg_error")
                    key = name.casefold()
                    if key in matches:
                        matches[key] = (account_id, name) if matches[key] is None else UNKNOWN
                result.searches.update(matches)
            except ValueError:
                pass
        result.nicknames = await self.nicknames(linked_ids)
        ids = list(
            dict.fromkeys(
                [
                    *linked_ids,
                    *clan_ids,
                    *(match[0] for match in result.searches.values() if isinstance(match, tuple)),
                ]
            )
        )
        for group in batched(ids, BATCH_SIZE):
            try:
                data = await self.request(
                    "clans/accountinfo",
                    account_id=",".join(map(str, group)),
                    fields="clan.clan_id,clan.tag,role",
                )
            except ValueError:
                continue
            for account_id in group:
                try:
                    result.clans[account_id] = self.parse_clan(data, account_id)
                except ValueError:
                    pass
        return result
