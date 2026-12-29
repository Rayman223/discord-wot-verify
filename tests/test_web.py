import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from wot_verify.birthdays import Birthdays
from wot_verify.security import States
from wot_verify.store import Store
from wot_verify.web import application


@pytest.fixture
async def env(tmp_path):
    store = Store(str(tmp_path / "test.sqlite3"))
    bot = SimpleNamespace(
        config=SimpleNamespace(region="eu", guild_id=1, public_url="https://example.org"),
        store=store,
        states=States("x" * 32, 1, store),
        is_ready=lambda: True,
        lock=asyncio.Lock(),
        member=AsyncMock(),
        wg=SimpleNamespace(nickname=AsyncMock(return_value="RealName")),
        openid=SimpleNamespace(verify=AsyncMock(return_value=10)),
        sync=AsyncMock(),
        audit=SimpleNamespace(emit=AsyncMock()),
    )
    async with TestClient(TestServer(application(bot))) as client:
        yield bot, client
    store.close()


async def invoke(bot, client, token=None, **extra):
    state = token or bot.states.issue(7)
    return await client.get(
        "/callback",
        params={"state": state, "status": "ok", "access_token": "secret", **extra},
        cookies={"wot_verification": hashlib.sha256(state.encode()).hexdigest()},
    )


async def test_callback_uses_verified_identity_and_rejects_replay(env):
    bot, client = env
    token = bot.states.issue(7)
    response = await invoke(bot, client, token, account_id="999", nickname="Forged")
    assert response.status == 200
    assert bot.store.get(7)["account_id"] == 10
    assert bot.store.get(7)["nickname"] == "RealName"
    assert bot.store.verification_notice(7)["account_id"] == 10
    assert response.headers["Cache-Control"] == "no-store"
    assert "secret" not in await response.text()
    assert (await invoke(bot, client, token)).status == 400
    assert bot.openid.verify.await_count == 1


@pytest.mark.parametrize("wg_available", [True, False])
async def test_new_verification_records_creation_date_without_coupling_identity_success(
    env, wg_available
):
    bot, client = env
    bot.birthdays = Birthdays(bot)
    created = 1352203200
    bot.wg.creation_dates = AsyncMock(return_value={10: created})
    if not wg_available:
        bot.wg.creation_dates.side_effect = ValueError("wg_error")
    response = await invoke(bot, client)
    assert response.status == 200
    assert bot.store.get(7)["account_id"] == 10
    assert bot.birthdays.store.created_at("eu", 10) == (created if wg_available else None)
    bot.sync.assert_awaited_once()


async def test_bad_assertion_and_missing_browser_cookie(env):
    bot, client = env
    bot.openid.verify.side_effect = ValueError("wg_error")
    assert (await invoke(bot, client)).status == 400
    assert bot.store.get(7) is None
    response = await client.get("/callback", params={"state": bot.states.issue(7)})
    assert response.status == 400


@pytest.mark.parametrize("cookie", ["", "wrong"])
async def test_browser_mismatch_explains_recovery_and_keeps_link_valid(env, cookie):
    bot, client = env
    state = bot.states.issue(7, 42)
    response = await client.get(
        "/callback", params={"state": state}, cookies={"wot_verification": cookie}
    )
    assert response.status == 400
    body = await response.text()
    assert "same browser" in body
    assert "https://discord.com/channels/1/42" in body
    bot.openid.verify.assert_not_awaited()
    assert (await invoke(bot, client, state)).status == 200


async def test_discord_failure_preserves_link_for_retry(env):
    bot, client = env
    bot.sync.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "")
    assert (await invoke(bot, client)).status == 409
    assert bot.store.get(7)["account_id"] == 10


async def test_concurrent_duplicate_callbacks(env):
    bot, client = env
    token = bot.states.issue(7)
    results = await asyncio.gather(invoke(bot, client, token), invoke(bot, client, token))
    assert sorted(r.status for r in results) == [200, 400]
    assert bot.openid.verify.await_count == 1


async def test_return_targets_signed_channel_and_never_forwards_token(env):
    bot, client = env
    response = await invoke(
        bot, client, bot.states.issue(7, 42), next="https://attacker.example", channel_id="999"
    )
    body = await response.text()
    assert "href='https://discord.com/channels/1/42'" in body
    assert "Return to Discord" in body
    assert "attacker.example" not in body
    assert "secret" not in body
    assert "style-src 'self'" in response.headers["Content-Security-Policy"]
    css = await client.get("/assets/return.css")
    assert css.status == 200
    assert css.content_type == "text/css"


async def test_partial_success_explains_hierarchy_and_clears_cookie(env):
    bot, client = env
    bot.sync.side_effect = ValueError("nickname_blocked")
    response = await invoke(bot, client, bot.states.issue(7, 42))
    body = await response.text()
    assert response.status == 409
    assert "Account linked" in body
    assert "your player role is in place" in body
    assert "no role hierarchy change is required" in body
    assert "https://discord.com/channels/1/42" in body
    assert response.cookies["wot_verification"]["max-age"] == "0"


@pytest.mark.parametrize("reason", ["clan_review", "clan_name_long"])
async def test_clan_review_explains_manual_resolution_without_retry(env, reason):
    bot, client = env
    bot.sync.side_effect = ValueError(reason)
    response = await invoke(bot, client, bot.states.issue(7, 42))
    body = await response.text()
    assert response.status == 409
    assert "Account linked" in body and "moderator" in body
    assert "<form" not in body and "wot_retry" not in response.cookies


async def test_invalid_state_returns_to_server_without_trusting_channel(env):
    bot, client = env
    token = bot.states.issue(7, 42).replace(".42.", ".999.")
    response = await invoke(bot, client, token)
    body = await response.text()
    assert response.status == 400
    assert "href='https://discord.com/channels/1'" in body
    assert "channels/1/999" not in body


@pytest.mark.parametrize("key", ["success", "nickname_blocked", "invalid_state"])
async def test_french_return_pages(env, key):
    from wot_verify.i18n import t

    bot, client = env
    bot.config.locale = "fr"
    if key == "nickname_blocked":
        bot.sync.side_effect = ValueError(key)
    if key == "invalid_state":
        response = await client.get("/callback")
    else:
        response = await invoke(bot, client, bot.states.issue(7, 42))
    body = await response.text()
    assert "lang='fr'" in body
    assert t(key, "fr") in body
    assert "Retourner sur Discord" in body
    assert "https://discord.com/channels/1" in body


async def retry_credentials(bot, client):
    import re

    bot.sync.side_effect = ValueError("nickname_error")
    response = await invoke(bot, client, bot.states.issue(7, 42))
    body = await response.text()
    csrf = re.search("name='csrf' value='([^']+)'", body)[1]
    cookie = response.cookies["wot_retry"].value
    assert response.cookies["wot_retry"]["httponly"]
    assert response.cookies["wot_retry"]["secure"]
    assert "form-action 'self'" in response.headers["Content-Security-Policy"]
    return cookie, csrf


async def post_retry(bot, client, cookie, csrf, **kwargs):
    return await client.post(
        "/resync",
        data=kwargs.pop("data", {"csrf": csrf}),
        cookies={"wot_retry": cookie},
        headers=kwargs.pop("headers", {"Origin": bot.config.public_url}),
        **kwargs,
    )


async def test_retry_success_and_replay_are_bound_to_original_identity(env):
    bot, client = env
    cookie, csrf = await retry_credentials(bot, client)
    bot.sync.side_effect = None
    response = await post_retry(
        bot, client, cookie, csrf, data={"csrf": csrf, "discord_id": "999", "account_id": "999"}
    )
    assert response.status == 200
    assert "channels/1/42" in await response.text()
    assert bot.sync.call_args.args[0]["discord_id"] == 7
    assert response.cookies["wot_retry"]["max-age"] == "0"
    assert (await post_retry(bot, client, cookie, csrf)).status == 400
    assert bot.sync.await_count == 2
    assert (await client.get("/resync")).status == 405


@pytest.mark.parametrize("attack", ["origin", "missing_origin", "cookie", "csrf", "duplicate"])
async def test_retry_rejects_cross_site_forged_or_duplicate_form(env, attack):
    bot, client = env
    cookie, csrf = await retry_credentials(bot, client)
    options = {}
    if attack == "origin":
        options["headers"] = {"Origin": "https://evil.example"}
    elif attack == "missing_origin":
        options["headers"] = {}
    elif attack == "cookie":
        cookie = "forged"
    elif attack == "csrf":
        csrf = "forged"
    else:
        options["data"] = [("csrf", csrf), ("csrf", csrf)]
    response = await post_retry(bot, client, cookie, csrf, **options)
    assert response.status in {400, 403}
    assert bot.sync.await_count == 1


@pytest.mark.parametrize(
    "invalid", ["expired", "unlinked", "changed_account", "unlinked_relinked", "region"]
)
async def test_retry_rejects_expired_or_replaced_link(env, invalid):
    bot, client = env
    cookie, csrf = await retry_credentials(bot, client)
    if invalid == "expired":
        bot.store.db.execute("UPDATE retry_sessions SET expires_at=0")
        bot.store.db.commit()
    elif invalid == "region":
        bot.config.region = "com"
    elif invalid == "changed_account":
        bot.store.db.execute("UPDATE links SET account_id=20 WHERE discord_id=7")
        bot.store.db.commit()
    else:
        bot.store.unlink(7)
        if invalid == "unlinked_relinked":
            bot.store.link(7, "eu", 10, "RealName")
    assert (await post_retry(bot, client, cookie, csrf)).status == 400
    assert bot.sync.await_count == 1


async def test_retry_rotates_tokens_limits_attempts_and_keeps_original_expiry(env):
    import re

    bot, client = env
    cookie, csrf = await retry_credentials(bot, client)
    expiry = bot.store.db.execute("SELECT expires_at FROM retry_sessions").fetchone()[0]
    for attempt in range(3):
        previous_cookie, previous_csrf = cookie, csrf
        response = await post_retry(bot, client, cookie, csrf)
        assert response.status == 409
        body = await response.text()
        assert (await post_retry(bot, client, previous_cookie, previous_csrf)).status == 400
        if attempt < 2:
            csrf = re.search("name='csrf' value='([^']+)'", body)[1]
            cookie = response.cookies["wot_retry"].value
            assert cookie != previous_cookie and csrf != previous_csrf
            assert (
                bot.store.db.execute("SELECT expires_at FROM retry_sessions").fetchone()[0]
                == expiry
            )
            assert (await post_retry(bot, client, cookie, csrf)).status == 429
            bot.store.db.execute("UPDATE retry_sessions SET next_attempt=0")
            bot.store.db.commit()
        else:
            assert "<form" not in body
    assert bot.sync.await_count == 4


async def test_concurrent_retry_executes_only_once(env):
    bot, client = env
    cookie, csrf = await retry_credentials(bot, client)
    bot.sync.side_effect = None
    responses = await asyncio.gather(
        post_retry(bot, client, cookie, csrf), post_retry(bot, client, cookie, csrf)
    )
    assert sorted(response.status for response in responses) == [200, 400]
    assert bot.sync.await_count == 2
