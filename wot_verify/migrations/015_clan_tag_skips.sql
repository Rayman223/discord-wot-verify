-- A deliberately skipped tag must not be inferred from a personal nickname on removal.
CREATE TABLE IF NOT EXISTS clan_tag_skips (
    discord_id INTEGER PRIMARY KEY
);
