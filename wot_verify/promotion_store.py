class PromotionStore:
    def __init__(self, db):
        self.db = db

    def open_request(self, guild_id, member_id):
        return self.db.execute(
            "SELECT * FROM promotions WHERE guild_id=? AND member_id=? AND closed=0",
            (guild_id, member_id),
        ).fetchone()

    def reserve(self, guild_id, member_id, channel_id, title, description, url):
        with self.db:
            created = (
                self.db.execute(
                    """
                INSERT INTO promotions (guild_id, member_id, channel_id, title, description, url)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, member_id) WHERE closed=0 DO NOTHING
                """,
                    (guild_id, member_id, channel_id, title, description, url),
                ).rowcount
                == 1
            )
        return self.open_request(guild_id, member_id), created

    def for_thread(self, guild_id, thread_id):
        return self.db.execute(
            "SELECT * FROM promotions WHERE guild_id=? AND thread_id=?", (guild_id, thread_id)
        ).fetchone()

    def save_thread(self, request_id, thread_id):
        with self.db:
            self.db.execute("UPDATE promotions SET thread_id=? WHERE id=?", (thread_id, request_id))

    def save_message(self, request_id, message_id):
        with self.db:
            self.db.execute(
                "UPDATE promotions SET message_id=? WHERE id=?", (message_id, request_id)
            )

    def choose(self, request_id, decision, moderator_id, reason):
        with self.db:
            return (
                self.db.execute(
                    """
                UPDATE promotions SET decision=?, moderator_id=?, reason=?
                WHERE id=? AND decision IS NULL AND closed=0
                """,
                    (decision, moderator_id, reason, request_id),
                ).rowcount
                == 1
            )

    def reset_acceptance(self, request_id):
        with self.db:
            self.db.execute(
                """
                UPDATE promotions SET decision=NULL, moderator_id=NULL
                WHERE id=? AND decision='accepted' AND role_granted=0 AND closed=0
                """,
                (request_id,),
            )

    def mark_granted(self, request_id):
        with self.db:
            self.db.execute("UPDATE promotions SET role_granted=1 WHERE id=?", (request_id,))

    def mark_published(self, request_id):
        with self.db:
            self.db.execute("UPDATE promotions SET published=1 WHERE id=?", (request_id,))

    def close(self, request_id):
        with self.db:
            self.db.execute("UPDATE promotions SET closed=1 WHERE id=?", (request_id,))
