-- Last unresolved outcome. Only fixed reason codes, never exception messages.
CREATE TABLE IF NOT EXISTS sync_issues (
    discord_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('discord', 'clan', 'technical')),
    reason TEXT NOT NULL,
    retry_after INTEGER NOT NULL DEFAULT 0
);
