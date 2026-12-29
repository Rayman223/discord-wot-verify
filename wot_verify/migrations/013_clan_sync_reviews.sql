-- An interrupted lookup cannot resolve an earlier clan review.
CREATE TABLE IF NOT EXISTS clan_sync_reviews (
    discord_id INTEGER PRIMARY KEY,
    clan_reason TEXT NOT NULL
);
INSERT OR IGNORE INTO clan_sync_reviews
    SELECT discord_id, reason FROM sync_issues WHERE kind='clan';
DELETE FROM sync_issues WHERE kind='clan';
