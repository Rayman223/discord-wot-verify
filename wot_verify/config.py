import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from .i18n import SUPPORTED_LOCALES


@dataclass(frozen=True)
class Config:
    discord_token: str
    wg_app_id: str
    state_secret: str
    guild_id: int
    role_id: int
    public_url: str
    region: str = "eu"
    database: str = "/data/verify.sqlite3"
    port: int = 8080
    clan_role_id: int = 0
    locale: str = "en"
    log_channel_id: int = 0
    visitor_role_id: int = 0
    birthday_channel_id: int = 0
    promotion_channel_id: int = 0
    moderator_role_id: int = 0
    contributor_role_id: int = 0

    @property
    def promotions_enabled(self):
        return bool(
            self.promotion_channel_id and self.moderator_role_id and self.contributor_role_id
        )

    @classmethod
    def load(cls):
        config = cls(
            discord_token=os.environ["DISCORD_TOKEN"],
            wg_app_id=os.environ["WG_APP_ID"],
            state_secret=os.environ["STATE_SECRET"],
            guild_id=int(os.environ["GUILD_ID"]),
            role_id=int(os.environ["ROLE_ID"]),
            public_url=os.environ["PUBLIC_URL"].rstrip("/"),
            log_channel_id=int(os.getenv("LOG_CHANNEL_ID", "0")),
            locale=os.getenv("LOCALE", "en"),
            region=os.getenv("WG_REGION", "eu"),
            database=os.getenv("DATABASE_PATH", "/data/verify.sqlite3"),
            port=int(os.getenv("PORT", "8080")),
            clan_role_id=int(os.getenv("CLAN_CONTACT_ROLE_ID", "0")),
            visitor_role_id=int(os.getenv("VISITOR_ROLE_ID", "0")),
            birthday_channel_id=int(os.getenv("BIRTHDAY_CHANNEL_ID", "0")),
            promotion_channel_id=int(os.getenv("PROMOTION_CHANNEL_ID", "0")),
            moderator_role_id=int(os.getenv("MODERATOR_ROLE_ID", "0")),
            contributor_role_id=int(os.getenv("CONTRIBUTOR_ROLE_ID", "0")),
        )
        if not 0 <= config.log_channel_id < 2**63:
            raise ValueError("LOG_CHANNEL_ID must be a positive channel ID, or 0 to disable")
        if not 0 <= config.birthday_channel_id < 2**63:
            raise ValueError("BIRTHDAY_CHANNEL_ID must be a positive channel ID, or 0 to disable")
        if config.locale not in SUPPORTED_LOCALES:
            raise ValueError("LOCALE must be en or fr")
        url = urlsplit(config.public_url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.path
            or url.query
            or url.fragment
            or url.username
        ):
            raise ValueError("PUBLIC_URL must be an HTTPS origin")
        if len(config.state_secret.encode()) < 32:
            raise ValueError("STATE_SECRET must contain at least 32 bytes")
        if config.region not in {"eu", "com", "asia"}:
            raise ValueError("WG_REGION must be eu, com or asia")
        if min(config.guild_id, config.role_id) <= 0:
            raise ValueError("Discord IDs must be positive")
        if config.clan_role_id < 0 or config.clan_role_id in {config.role_id, config.guild_id}:
            raise ValueError(
                "CLAN_CONTACT_ROLE_ID must be a separate positive role ID, or 0 to disable"
            )
        if not 0 <= config.visitor_role_id < 2**63 or config.visitor_role_id in {
            config.role_id,
            config.guild_id,
            config.clan_role_id or -1,
        }:
            raise ValueError("VISITOR_ROLE_ID must be a separate positive role ID, or 0 to disable")
        for name, value in (
            ("PROMOTION_CHANNEL_ID", config.promotion_channel_id),
            ("MODERATOR_ROLE_ID", config.moderator_role_id),
            ("CONTRIBUTOR_ROLE_ID", config.contributor_role_id),
        ):
            if not 0 <= value < 2**63:
                raise ValueError(f"{name} must be a positive Discord ID, or 0 to disable")
        if config.moderator_role_id == config.guild_id:
            raise ValueError("MODERATOR_ROLE_ID cannot be the @everyone role")
        if config.contributor_role_id and config.contributor_role_id in {
            config.guild_id,
            config.moderator_role_id,
            config.role_id,
            config.clan_role_id,
            config.visitor_role_id,
        }:
            raise ValueError("CONTRIBUTOR_ROLE_ID must be a separate role")
        return config
