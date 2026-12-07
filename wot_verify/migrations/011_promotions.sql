CREATE TABLE IF NOT EXISTS promotions (
    id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    member_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    url TEXT,
    thread_id INTEGER UNIQUE,
    message_id INTEGER,
    decision TEXT CHECK (decision IN ('accepted', 'refused')),
    moderator_id INTEGER,
    reason TEXT,
    role_granted INTEGER NOT NULL DEFAULT 0,
    published INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_promotion_per_member
    ON promotions (guild_id, member_id) WHERE closed = 0;
