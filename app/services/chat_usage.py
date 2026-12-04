"""Account-wide admission: pending requests count against the weekly allowance."""
import logging
from uuid import uuid4

import psycopg
from fastapi import HTTPException
from app.services.family_repository import FamilyRepository
from app.services.plan_access import access_decision, effective_plan


log = logging.getLogger(__name__)


class ChatUsage:
    def __init__(self, principal, request_id=None):
        self.principal = principal
        self.request_id = request_id or uuid4()
        self.repository = FamilyRepository()
        self._reserved_at = None

    def reserve(self):
        with self.repository.transaction(self.principal) as db:
            uid = self.principal.user.user_id
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                       ("chat-usage:" + str(uid),))
            if db.execute("SELECT 1 FROM chat_weekly_usage WHERE user_id=%s AND request_id=%s",
                          (uid, self.request_id)).fetchone():
                raise HTTPException(409, "This message has already been submitted.")
            week = db.execute("SELECT date_trunc('week', NOW() AT TIME ZONE 'UTC')::date AS start").fetchone()["start"]
            used = db.execute("SELECT COUNT(*) AS used FROM chat_weekly_usage WHERE user_id=%s AND week_start=%s",
                              (uid, week)).fetchone()["used"]
            decision = access_decision(plan=effective_plan(db, uid), action="chat_message", used=used)
            if not decision["allowed"]:
                raise HTTPException(402, detail={**decision,
                    "message": "You've used your 10 weekly messages. Explore plans to keep chatting."})
            reservation = db.execute(
                """INSERT INTO chat_weekly_usage(user_id,request_id,week_start)
                   VALUES (%s,%s,%s) RETURNING created_at""",
                (uid, self.request_id, week),
            ).fetchone()
        self._reserved_at = reservation["created_at"]

    def finish(self, *, completed):
        if self._reserved_at is None:
            return
        reservation = (self.principal.user.user_id, self.request_id, self._reserved_at)
        if completed:
            with self.repository.transaction(self.principal) as db:
                updated = db.execute(
                    """UPDATE chat_weekly_usage SET completed=TRUE
                       WHERE user_id=%s AND request_id=%s AND created_at=%s AND NOT completed""",
                    reservation,
                )
                if updated.rowcount != 1:
                    raise HTTPException(409, "This message is no longer active.")
        else:
            # A revoked session must not strand allowance that this request reserved.
            try:
                with psycopg.connect(self.repository.database_url, connect_timeout=3) as db:
                    db.execute("SET LOCAL statement_timeout = '3s'")
                    db.execute(
                        """DELETE FROM chat_weekly_usage
                           WHERE user_id=%s AND request_id=%s AND created_at=%s AND NOT completed""",
                        reservation,
                    )
            except psycopg.Error:
                log.warning("Unable to release a pending chat allowance reservation.")
                return
        self._reserved_at = None
