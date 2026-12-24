import json
import logging
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

from .alarms import AlarmInterval, intervals, matches
from .config import CameraConfig, Settings, telegram_routes
from .errors import BridgeError

log = logging.getLogger("tapo_bridge")
PAGE_SIZE = 50
LEGACY_UNVERIFIED = "legacy-unverified"

CAMERA_VIEW = """
    SELECT c.id,c.name,c.label,c.model,c.present,c.enabled,c.timezone,c.chat_id,c.topic_id,
           c.last_poll,c.status,b.day AS backfill_day,b.end_day AS backfill_end
    FROM cameras c LEFT JOIN backfill b ON b.camera_id=c.id
"""
JOB_VIEW = """
    SELECT j.id,j.camera_id,j.start,j.end,j.state,j.attempts,j.next_at,j.error,j.bytes,j.sent_at,
           j.chat_id AS delivery_chat,j.topic_id AS delivery_topic,
           coalesce(nullif(c.label,''),c.name) AS camera,
           (SELECT count(*) FROM parts WHERE job_id=j.id) AS parts,
           (SELECT count(*) FROM parts WHERE job_id=j.id AND state='sent') AS delivered_parts
    FROM jobs j JOIN cameras c ON c.id=j.camera_id
"""


class DB:
    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=1)
        path.chmod(0o600)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        migrations = Path(__file__).with_name("migrations")
        current = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if current > 1:
            self.conn.close()
            raise RuntimeError("database_version_too_new")
        if current == 0:
            initial = (migrations / "001_initial.sql").read_text()
            self.conn.executescript(f"BEGIN IMMEDIATE;\n{initial}\nPRAGMA user_version=1;\nCOMMIT;")
        # Additive extensions preserve the baseline tables and use transactional
        # schema markers. Multi-recipient/held state requires the deployment
        # rollback guard because older workers cannot interpret it safely.
        for extension in sorted(migrations.glob("0[0-9][0-9]_*.sql")):
            if extension.name.startswith("001_"):
                continue
            marker = f"schema:{extension.stem}"
            if not self.get(marker):
                self.conn.executescript(
                    f"BEGIN IMMEDIATE;\n{extension.read_text()}\n"
                    f"INSERT INTO config VALUES ('{marker}', 'true');\nCOMMIT;"
                )
        self._import_legacy_recipients()

    def _import_legacy_recipients(self):
        # A permitted return to the single-recipient release can create new
        # legacy pinned jobs after migration 004 has already run. Import these
        # on each newer startup without altering any existing recipient state.
        with self.transaction():
            rows = self.conn.execute(
                """INSERT INTO job_recipients(job_id,chat_id,topic_id)
                   SELECT j.id,j.chat_id,coalesce(j.topic_id,0) FROM jobs j
                   WHERE j.chat_id IS NOT NULL AND NOT EXISTS
                         (SELECT 1 FROM job_recipients r WHERE r.job_id=j.id)
                   RETURNING id"""
            ).fetchall()
            self.conn.executemany(
                """INSERT INTO recipient_parts(recipient_id,number,state,attempts,next_at,error,message_id)
                   SELECT r.id,p.number,CASE WHEN p.state='sent' THEN 'sent'
                       WHEN p.state='sending' THEN 'uncertain'
                       WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent')
                            AND j.state IN ('retry','failed','oversize') THEN j.state ELSE 'pending' END,
                       CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.attempts ELSE 0 END,
                       CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.next_at ELSE 0 END,
                       CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.error END,
                       p.message_id
                   FROM job_recipients r JOIN jobs j ON j.id=r.job_id JOIN parts p ON p.job_id=j.id
                   WHERE r.id=?""",
                [(row["id"],) for row in rows],
            )

    def close(self):
        self.conn.close()

    @contextmanager
    def transaction(self):
        with self.conn:
            yield

    def all(self, query, values=()):
        return [dict(row) for row in self.conn.execute(query, values)]

    def one(self, query, values=()):
        row = self.conn.execute(query, values).fetchone()
        return dict(row) if row is not None else None

    def get(self, key, default=None):
        row = self.one("SELECT value FROM config WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def put(self, key, value):
        with self.transaction():
            self.conn.execute(
                "INSERT INTO config VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    def settings(self):
        return Settings.model_validate(self.get("settings", {}))

    def event(self, level, code, camera_id=None, job_id=None):
        with self.transaction():
            self.conn.execute(
                "INSERT INTO events(at,level,code,camera_id,job_id) VALUES (?,?,?,?,?)",
                (int(time.time()), level, code, camera_id, job_id),
            )
        log.log(getattr(logging, level), "%s camera=%s job=%s", code, camera_id, job_id)

    def discover(self, cameras):
        with self.transaction():
            self.conn.execute("UPDATE cameras SET present=0 WHERE present=1")
            self.conn.executemany(
                """INSERT INTO cameras(device_id,host,name,model) VALUES (?,?,?,?)
                   ON CONFLICT(device_id) DO UPDATE SET name=excluded.name,host=excluded.host,
                   model=excluded.model,present=1""",
                [
                    (c.device_id, c.app_server, c.name[:120] or c.model[:80] or "Tapo", c.model[:80])
                    for c in cameras
                ],
            )

    def camera(self, camera_id):
        return self.one("SELECT * FROM cameras WHERE id=?", (camera_id,))

    def remember_alarm(self, camera_id, occurred_at, raw_type):
        with self.transaction():
            return bool(
                self.conn.execute(
                    "INSERT OR IGNORE INTO camera_alarms(camera_id,occurred_at,raw_type) VALUES (?,?,?)",
                    (camera_id, occurred_at, raw_type),
                ).rowcount
            )

    def latest_alarm(self, camera_id):
        return self.one(
            """SELECT occurred_at,CASE WHEN count(*)=1 THEN min(raw_type) ELSE '' END AS raw_type
               FROM camera_alarms WHERE camera_id=? GROUP BY occurred_at ORDER BY occurred_at DESC LIMIT 1""",
            (camera_id,),
        )

    def alarms_in(self, camera_id, start, end, limit=-1):
        return AlarmInterval(
            self.all(
                """SELECT occurred_at,raw_type,clip_start,clip_end,ambiguous FROM camera_alarms
                   WHERE camera_id=? AND occurred_at>=? AND occurred_at<? ORDER BY occurred_at
                   LIMIT ?""",
                (camera_id, start, end, limit),
            )
        )

    def correlate_alarms(self, camera_id, clips):
        recordings = intervals(clips)
        if not recordings:
            return AlarmInterval([])
        first, last = recordings[0][0], max(end for _, end in recordings)
        observed = self.alarms_in(camera_id, first, last)
        changes = []
        for alarm, start, end, ambiguous in matches(recordings, observed.rows):
            if alarm["ambiguous"] or (start, end, ambiguous) == (
                alarm["clip_start"],
                alarm["clip_end"],
                alarm["ambiguous"],
            ):
                continue
            changes.append((start, end, ambiguous, camera_id, alarm["occurred_at"], alarm["raw_type"]))
            alarm.update(clip_start=start, clip_end=end, ambiguous=ambiguous)
        if changes:
            with self.transaction():
                self.conn.executemany(
                    """UPDATE camera_alarms SET clip_start=?,clip_end=?,ambiguous=?
                       WHERE camera_id=? AND occurred_at=? AND raw_type=?""",
                    changes,
                )
        return observed

    def record_ontapo_environment(self, version):
        previous = self.get("ontapo_environment")
        current = [version, str(Path(sys.prefix).resolve())]
        if current == previous:
            return
        with self.transaction():
            self.conn.execute(
                "INSERT OR REPLACE INTO config VALUES ('ontapo_environment', ?)",
                (json.dumps(current),),
            )
            if previous is not None:
                self.conn.execute("DELETE FROM camera_features")
                self.conn.execute("INSERT OR REPLACE INTO config VALUES ('ontapo_resurvey', 'true')")

    def invalidate_features(self):
        with self.transaction():
            self.conn.execute("DELETE FROM camera_features")
            self.conn.execute("DELETE FROM camera_monitor")

    def manual_job(self, camera_id, start, end, video_type, now):
        with self.transaction():
            if self.one("SELECT 1 FROM delivered WHERE camera_id=? AND start=?", (camera_id, start)):
                return None
            previous = self.one(
                "SELECT id,end,video_type,state FROM jobs WHERE camera_id=? AND start=?",
                (camera_id, start),
            )
            if previous and (previous["end"], previous["video_type"]) != (end, video_type):
                # A previously indexed recording may have grown. Explicitly
                # selecting its new settled extent must not silently enqueue
                # the older, shorter version. Never replace a job with active
                # or previously prepared parts: its delivery may be in flight.
                if (
                    end < previous["end"]
                    or previous["state"] not in {"pending", "retry", "failed", "oversize"}
                    or self.parts(previous["id"])
                ):
                    raise BridgeError("archive_clip_changed")
                self.conn.execute(
                    """UPDATE jobs SET end=?,video_type=?,state='pending',attempts=0,next_at=0,
                       updated=?,error=NULL,bytes=NULL,manual=1 WHERE id=?""",
                    (end, video_type, now, previous["id"]),
                )
                self._sync_pre_media_hold(previous["id"])
            else:
                self.conn.execute(
                    """INSERT INTO jobs(camera_id,start,end,video_type,updated,manual) VALUES (?,?,?,?,?,1)
                       ON CONFLICT(camera_id,start) DO UPDATE SET manual=1""",
                    (camera_id, start, end, video_type, now),
                )
            return self.one(
                "SELECT id,state FROM jobs WHERE camera_id=? AND start=?", (camera_id, start)
            )

    def configure_camera(self, camera_id, config: CameraConfig, now: int):
        old = self.camera(camera_id)
        if old is None:
            return False
        with self.transaction():
            self.conn.execute(
                """UPDATE cameras SET enabled=?,label=?,timezone=?,chat_id=?,topic_id=?,
                   activation=CASE WHEN ? THEN coalesce(activation,?) ELSE activation END,
                   revision=revision+1,status=CASE WHEN ? THEN 'waiting' ELSE 'paused' END
                   WHERE id=?""",
                (
                    config.enabled,
                    config.label,
                    config.timezone,
                    config.chat_id,
                    config.topic_id,
                    config.enabled,
                    now,
                    config.enabled,
                    camera_id,
                ),
            )
            if len(telegram_routes(config.chat_id, config.topic_id)) > 1:
                self._mark_multi_route()
            if old["timezone"] != config.timezone:
                if old["cursor_day"]:
                    overlap = (date.fromisoformat(old["cursor_day"]) - timedelta(days=1)).isoformat()
                    self.conn.execute("UPDATE cameras SET cursor_day=? WHERE id=?", (overlap, camera_id))
                self.conn.execute("DELETE FROM observations WHERE camera_id=?", (camera_id,))
        return True

    def set_backfill(self, camera_id, first, last):
        with self.transaction():
            return bool(
                self.conn.execute(
                    """INSERT OR IGNORE INTO backfill(camera_id,day,end_day)
                   SELECT id,?,? FROM cameras WHERE id=? AND enabled=1 AND present=1""",
                    (first, last, camera_id),
                ).rowcount
            )

    def scan(self, camera_id, day, clips, floor, now, settings, *, revision):
        """Return whether all eligible clips observed on this day have settled."""
        camera = self.camera(camera_id)
        if (
            not camera
            or camera["revision"] != revision
            or not camera["enabled"]
            or not camera["present"]
        ):
            return False
        # A newer end time supersedes an earlier index row for the same start.
        candidates = {}
        for clip in clips:
            start, end = int(clip.start.timestamp()), int(clip.end.timestamp())
            if (
                start >= floor
                and end > start
                and (start not in candidates or end > candidates[start][0])
            ):
                candidates[start] = (end, clip.video_type)
        observed = {
            r["start"]: r
            for r in self.all(
                "SELECT start,end,first_seen FROM observations WHERE camera_id=?", (camera_id,)
            )
        }
        existing = {
            r["start"]
            for r in self.all(
                """SELECT start FROM jobs WHERE camera_id=? AND start BETWEEN ? AND ?
               UNION SELECT start FROM delivered WHERE camera_id=? AND start BETWEEN ? AND ?""",
                (
                    camera_id,
                    min(candidates, default=0),
                    max(candidates, default=0),
                    camera_id,
                    min(candidates, default=0),
                    max(candidates, default=0),
                ),
            )
        }
        settled = True
        with self.transaction():
            missing = self.all(
                "SELECT start FROM observations WHERE camera_id=? AND day=?", (camera_id, day)
            )
            self.conn.executemany(
                "DELETE FROM observations WHERE camera_id=? AND start=?",
                [(camera_id, r["start"]) for r in missing if r["start"] not in candidates],
            )
            for start, (end, video_type) in candidates.items():
                if start in existing:
                    continue
                previous = observed.get(start)
                stable = previous and previous["end"] == end
                if (
                    stable
                    and now - previous["first_seen"] >= settings.stable_seconds
                    and now - end >= settings.settle_seconds
                ):
                    self.conn.execute(
                        "INSERT INTO jobs(camera_id,start,end,video_type,updated) VALUES (?,?,?,?,?)",
                        (camera_id, start, end, video_type, now),
                    )
                    self.conn.execute(
                        "DELETE FROM observations WHERE camera_id=? AND start=?", (camera_id, start)
                    )
                else:
                    settled = False
                    if not stable:
                        self.conn.execute(
                            "INSERT OR REPLACE INTO observations VALUES (?,?,?,?,?)",
                            (camera_id, start, end, day, now),
                        )
        return settled

    def advance(self, camera_id, day, *, manual):
        tomorrow = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        with self.transaction():
            if manual:
                self.conn.execute(
                    "DELETE FROM backfill WHERE camera_id=? AND day=? AND end_day=day", (camera_id, day)
                )
                self.conn.execute(
                    "UPDATE backfill SET day=? WHERE camera_id=? AND day=?", (tomorrow, camera_id, day)
                )
            else:
                self.conn.execute("UPDATE cameras SET cursor_day=? WHERE id=?", (tomorrow, camera_id))

    def poll_status(self, camera_id, revision, status, now=None):
        with self.transaction():
            self.conn.execute(
                "UPDATE cameras SET status=?,last_poll=coalesce(?,last_poll) WHERE id=? AND revision=?",
                (status, now, camera_id, revision),
            )

    def recover(self):
        with self.transaction():
            self.conn.execute("UPDATE jobs SET state='retry' WHERE state='preparing'")
            self.conn.execute(
                """UPDATE jobs SET state='uncertain',error='delivery_uncertain'
                   WHERE state='sending' AND EXISTS
                   (SELECT 1 FROM parts WHERE job_id=jobs.id AND state='sending')"""
            )
            self.conn.execute("UPDATE jobs SET state='ready' WHERE state='sending'")
            self.conn.execute("UPDATE camera_alerts SET state='uncertain' WHERE state='sending'")
            jobs_uncertain = self.conn.execute(
                "UPDATE recipient_parts SET state='uncertain',error='delivery_uncertain' WHERE state='sending'"
            ).rowcount
            alerts_uncertain = self.conn.execute(
                "UPDATE alert_recipients SET state='uncertain',error='delivery_uncertain' WHERE state='sending'"
            ).rowcount
            if jobs_uncertain or alerts_uncertain:
                self._mark_recipient_state()
            for row in self.all(
                "SELECT DISTINCT r.job_id FROM job_recipients r JOIN jobs j ON j.id=r.job_id WHERE j.state NOT IN ('sent','discarded')"
            ):
                self._sync_job(row["job_id"])
            for row in self.all(
                "SELECT DISTINCT r.alert_id FROM alert_recipients r JOIN camera_alerts a ON a.id=r.alert_id WHERE a.state!='sent'"
            ):
                self._sync_alert(row["alert_id"])

    def next_job(self, now, global_chat, cloud_ready):
        return self.one(
            """SELECT j.*,c.device_id,c.host,c.model,c.timezone,coalesce(nullif(c.label,''),c.name) AS camera,
                      c.chat_id AS override_chat,c.topic_id AS override_topic
               FROM jobs j JOIN cameras c ON c.id=j.camera_id
               WHERE j.state IN ('pending','retry','ready') AND j.next_at<=?
               AND c.present=1 AND (c.enabled=1 OR j.manual=1) AND coalesce(j.chat_id,c.chat_id,?) IS NOT NULL
               AND (? OR EXISTS(SELECT 1 FROM parts WHERE job_id=j.id))
               AND (NOT EXISTS(SELECT 1 FROM job_recipients WHERE job_id=j.id)
                    OR EXISTS(SELECT 1 FROM job_recipients WHERE job_id=j.id AND held=0))
               ORDER BY j.start,j.id LIMIT 1""",
            (now, global_chat, cloud_ready),
        )

    def update_job(self, job_id, state, *, error=None, attempts=None, next_at=0, size=None):
        with self.transaction():
            self.conn.execute(
                """UPDATE jobs SET state=?,error=?,attempts=coalesce(?,attempts),next_at=?,
                   bytes=coalesce(?,bytes),updated=? WHERE id=?""",
                (state, error, attempts, next_at, size, int(time.time()), job_id),
            )
            # A route can be revoked while preparation runs outside the
            # Telegram lock. Re-project a transient preparation failure now,
            # even if no media parts have been created yet.
            self._sync_pre_media_hold(job_id)

    def prepared(self, job_id, sizes):
        with self.transaction():
            self.conn.executemany(
                "INSERT INTO parts(job_id,number,bytes) VALUES (?,?,?)",
                [(job_id, number, size) for number, size in enumerate(sizes, 1)],
            )
            self.conn.execute(
                "UPDATE jobs SET state='ready',bytes=?,attempts=0,error=NULL,updated=? WHERE id=?",
                (sum(sizes), int(time.time()), job_id),
            )
            self.conn.execute(
                """INSERT INTO recipient_parts(recipient_id,number)
                   SELECT r.id,p.number FROM job_recipients r JOIN parts p ON p.job_id=r.job_id
                   WHERE r.job_id=?""",
                (job_id,),
            )
            self._sync_job(job_id)

    def parts(self, job_id):
        return self.all("SELECT * FROM parts WHERE job_id=? ORDER BY number", (job_id,))

    def intent(self, job_id, part, chat, topic):
        with self.transaction():
            self.conn.execute(
                "UPDATE jobs SET state='sending',chat_id=?,topic_id=?,updated=? WHERE id=?",
                (chat, topic, int(time.time()), job_id),
            )
            self.conn.execute(
                "UPDATE parts SET state='sending' WHERE job_id=? AND number=?", (job_id, part)
            )

    def reject_part(self, job_id, part, state, attempts, delay, error):
        with self.transaction():
            self.conn.execute(
                "UPDATE parts SET state='pending' WHERE job_id=? AND number=?", (job_id, part)
            )
            self.conn.execute(
                """UPDATE jobs SET state=?,attempts=?,next_at=?,error=?,updated=?,
                   chat_id=CASE WHEN EXISTS(SELECT 1 FROM parts WHERE job_id=? AND state='sent')
                               THEN chat_id END,
                   topic_id=CASE WHEN EXISTS(SELECT 1 FROM parts WHERE job_id=? AND state='sent')
                                 THEN topic_id END WHERE id=?""",
                (state, attempts, delay, error, int(time.time()), job_id, job_id, job_id),
            )

    def confirm_part(self, job_id, part, message_id):
        now = int(time.time())
        with self.transaction():
            self.conn.execute(
                "UPDATE parts SET state='sent',message_id=? WHERE job_id=? AND number=?",
                (message_id, job_id, part),
            )
            if self.one("SELECT 1 FROM parts WHERE job_id=? AND state!='sent'", (job_id,)):
                self.conn.execute(
                    "UPDATE jobs SET state='ready',error=NULL,attempts=0,next_at=0,updated=? WHERE id=?",
                    (now, job_id),
                )
                return False
            self.conn.execute(
                "INSERT OR IGNORE INTO delivered SELECT camera_id,start FROM jobs WHERE id=?", (job_id,)
            )
            self.conn.execute(
                "UPDATE jobs SET state='sent',error=NULL,sent_at=?,updated=? WHERE id=?",
                (now, now, job_id),
            )
            return True

    def retry(self, job_id):
        with self.transaction():
            changed = self.conn.execute(
                """UPDATE jobs SET state='retry',attempts=0,error=NULL,next_at=0,updated=?
                   WHERE id=? AND state IN ('failed','oversize','retry')""",
                (int(time.time()), job_id),
            ).rowcount
            if changed:
                self._sync_pre_media_hold(job_id)
            return bool(changed)

    def discard(self, job_id):
        with self.transaction():
            changed = self.conn.execute(
                """UPDATE jobs SET state='discarded',updated=? WHERE id=?
                   AND state IN ('failed','oversize','held')""",
                (int(time.time()), job_id),
            ).rowcount
            if changed:
                self.conn.execute(
                    "INSERT OR IGNORE INTO delivered SELECT camera_id,start FROM jobs WHERE id=?",
                    (job_id,),
                )
                self.conn.execute(
                    "UPDATE recipient_parts SET state='discarded' WHERE recipient_id IN (SELECT id FROM job_recipients WHERE job_id=?) AND state!='sent'",
                    (job_id,),
                )
                self.conn.execute("DELETE FROM parts WHERE job_id=? AND state!='sent'", (job_id,))
            return bool(changed)

    def recover_uncertain(self, job_id, *, received, recipient_id=None):
        if self.one("SELECT 1 FROM job_recipients WHERE job_id=?", (job_id,)):
            with self.transaction():
                rows = self.all(
                    """SELECT p.* FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id
                    WHERE r.job_id=? AND p.state='uncertain' AND (? IS NULL OR r.id=?)""",
                    (job_id, recipient_id, recipient_id),
                )
                if len(rows) != 1:
                    return False
                part = rows[0]
                self.conn.execute(
                    """UPDATE recipient_parts SET state=?,attempts=0,next_at=0,error=NULL
                    WHERE recipient_id=? AND number=?""",
                    ("sent" if received else "pending", part["recipient_id"], part["number"]),
                )
                self._sync_job(job_id)
                return True
        if recipient_id is not None:
            return False
        job = self.one("SELECT state FROM jobs WHERE id=?", (job_id,))
        part = self.one("SELECT number FROM parts WHERE job_id=? AND state='sending'", (job_id,))
        if not job or job["state"] != "uncertain" or not part:
            return False
        if received:
            self.confirm_part(job_id, part["number"], None)
        else:
            with self.transaction():
                self.conn.execute(
                    "UPDATE parts SET state='pending' WHERE job_id=? AND number=?",
                    (job_id, part["number"]),
                )
                self.conn.execute(
                    "UPDATE jobs SET state='ready',attempts=0,next_at=0,error=NULL,updated=? WHERE id=?",
                    (int(time.time()), job_id),
                )
        return True

    def prune(self, before):
        with self.transaction():
            self.conn.execute("DELETE FROM events WHERE at<?", (before,))
            self.conn.execute(
                """DELETE FROM camera_alarms AS old WHERE occurred_at<?
                   AND occurred_at < (SELECT max(occurred_at) FROM camera_alarms
                                      WHERE camera_id=old.camera_id)""",
                (before,),
            )
            self.conn.execute("DELETE FROM camera_alerts WHERE at<? AND state='sent'", (before,))
            self.conn.execute(
                "DELETE FROM jobs WHERE updated<? AND state IN ('sent','discarded')", (before,)
            )
            self.conn.execute("DELETE FROM observations WHERE first_seen<?", (before,))

    @staticmethod
    def _routes(chat_id, topic_id):
        try:
            return telegram_routes(chat_id, topic_id)
        except (ValueError, TypeError):
            # A malformed legacy or interrupted configuration must not be used
            # as a Telegram destination. Leave its work pending/held.
            return ()

    @staticmethod
    def _route_allowed(destination, allowed):
        chat, topic = destination
        return any(
            chat.casefold() == candidate.casefold() and topic == target for candidate, target in allowed
        )

    @classmethod
    def effective_routes(cls, override_chat, override_topic, route):
        if override_chat:
            return cls._routes(override_chat, override_topic)
        return cls._routes(route.get("chat_id"), route.get("topic_id"))

    def _mark_multi_route(self):
        self.conn.execute("INSERT OR REPLACE INTO config VALUES ('telegram_multi_route_used','true')")

    def _mark_recipient_state(self):
        self.conn.execute(
            "INSERT OR REPLACE INTO config VALUES ('telegram_recipient_state_used','true')"
        )

    def ensure_job_recipients(self, job, route, digest):
        """Pin the whole destination set once, before preparation or delivery."""
        job_id = job["id"]
        with self.transaction():
            if self.one("SELECT 1 FROM job_recipients WHERE job_id=?", (job_id,)):
                return True
            allowed = self.effective_routes(job["override_chat"], job["override_topic"], route)
            destinations = self._routes(job["chat_id"], job["topic_id"]) if job["chat_id"] else allowed
            if not destinations:
                # Never guess where a legacy ambiguous/confirmed part was sent.
                if any(p["state"] in {"sent", "sending"} for p in self.parts(job_id)):
                    self.conn.execute(
                        "UPDATE jobs SET state='uncertain',error='delivery_uncertain' WHERE id=?",
                        (job_id,),
                    )
                return False
            if not job["chat_id"] and any(p["state"] in {"sent", "sending"} for p in self.parts(job_id)):
                self.conn.execute(
                    "UPDATE jobs SET state='uncertain',error='delivery_uncertain' WHERE id=?", (job_id,)
                )
                return False
            if len(destinations) > 1:
                self._mark_multi_route()
            if any(
                not digest or not self._route_allowed(destination, allowed)
                for destination in destinations
            ):
                self._mark_recipient_state()
            self.conn.executemany(
                "INSERT INTO job_recipients(job_id,chat_id,topic_id,token_digest,held) VALUES (?,?,?,?,?)",
                [
                    (
                        job_id,
                        chat,
                        topic or 0,
                        digest,
                        int(not digest or not self._route_allowed((chat, topic), allowed)),
                    )
                    for chat, topic in destinations
                ],
            )
            self.conn.execute(
                "UPDATE jobs SET chat_id=?,topic_id=? WHERE id=?",
                (
                    ";".join(chat for chat, _ in destinations),
                    destinations[0][1] if len(destinations) == 1 else None,
                    job_id,
                ),
            )
            # Copy legacy progress if present (e.g. migrated outstanding jobs).
            # New jobs prepare physical files only after this snapshot.
            self.conn.execute(
                """INSERT INTO recipient_parts(recipient_id,number,state,attempts,next_at,error,message_id)
                   SELECT r.id,p.number,CASE WHEN p.state='sent' THEN 'sent'
                       WHEN p.state='sending' THEN 'uncertain'
                       WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent')
                            AND j.state IN ('retry','failed','oversize') THEN j.state ELSE 'pending' END,
                       CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.attempts ELSE 0 END,
                       CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.next_at ELSE 0 END,
                       CASE WHEN p.number=(SELECT min(number) FROM parts WHERE job_id=j.id AND state!='sent') THEN j.error END,
                       p.message_id
                   FROM job_recipients r JOIN jobs j ON j.id=r.job_id JOIN parts p ON p.job_id=j.id
                   WHERE r.job_id=?""",
                (job_id,),
            )
            self._sync_job(job_id)
            return True

    def _heads(self, job_id):
        return self.all(
            """SELECT r.id AS recipient_id,r.held,r.chat_id,r.topic_id,r.token_digest,p.number,p.state,p.attempts,p.next_at,p.error,
                      physical.bytes
               FROM job_recipients r JOIN recipient_parts p ON p.recipient_id=r.id
               LEFT JOIN parts physical ON physical.job_id=r.job_id AND physical.number=p.number
               WHERE r.job_id=? AND p.state!='sent' AND NOT EXISTS
               (SELECT 1 FROM recipient_parts prior WHERE prior.recipient_id=r.id AND prior.number<p.number AND prior.state!='sent')
               ORDER BY r.id""",
            (job_id,),
        )

    def _sync_pre_media_hold(self, job_id):
        """Hold an unprepared snapshot whose destinations are all revoked."""
        job = self.one("SELECT state,attempts,next_at,error FROM jobs WHERE id=?", (job_id,))
        if (
            not job
            or job["state"] not in {"pending", "retry", "ready", "held"}
            or self.one("SELECT 1 FROM parts WHERE job_id=?", (job_id,))
            or self.one(
                "SELECT 1 FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id WHERE r.job_id=?",
                (job_id,),
            )
        ):
            # In particular, never mark an active preparation discardable.
            return
        recipients = self.job_recipients(job_id)
        if not recipients:
            return
        all_held = all(recipient["held"] for recipient in recipients)
        if all_held and job["state"] != "held":
            # Keep preparation error, attempts and deadline intact.
            state = "held"
        elif not all_held and job["state"] == "held":
            state = "retry" if job["attempts"] or job["next_at"] or job["error"] else "pending"
        else:
            return
        self.conn.execute(
            "UPDATE jobs SET state=?,updated=? WHERE id=?", (state, int(time.time()), job_id)
        )

    def _sync_job(self, job_id):
        """Project per-recipient progress into the existing physical queue."""
        job = self.one("SELECT state FROM jobs WHERE id=?", (job_id,))
        if not job or job["state"] == "discarded":
            return False
        if not self.one(
            "SELECT 1 FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id WHERE r.job_id=?",
            (job_id,),
        ):
            self._sync_pre_media_hold(job_id)
            return False
        self.conn.execute(
            """UPDATE parts SET state=CASE
                  WHEN NOT EXISTS(SELECT 1 FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id
                                  WHERE r.job_id=parts.job_id AND p.number=parts.number AND p.state!='sent') THEN 'sent'
                  WHEN EXISTS(SELECT 1 FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id
                              WHERE r.job_id=parts.job_id AND p.number=parts.number AND p.state IN ('sending','uncertain')) THEN 'sending'
                  ELSE 'pending' END,
                  message_id=CASE WHEN (SELECT count(*) FROM job_recipients WHERE job_id=parts.job_id)=1 THEN
                     (SELECT p.message_id FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id
                      WHERE r.job_id=parts.job_id AND p.number=parts.number) ELSE NULL END
               WHERE job_id=?""",
            (job_id,),
        )
        heads = self._heads(job_id)
        now = int(time.time())
        if not heads:
            self.conn.execute(
                "INSERT OR IGNORE INTO delivered SELECT camera_id,start FROM jobs WHERE id=?", (job_id,)
            )
            self.conn.execute(
                "UPDATE jobs SET state='sent',error=NULL,attempts=0,next_at=0,sent_at=coalesce(sent_at,?),updated=? WHERE id=?",
                (now, now, job_id),
            )
            return True
        sending = next((p for p in heads if p["state"] == "sending"), None)
        runnable = [p for p in heads if not p["held"] and p["state"] in {"pending", "retry"}]
        if sending:
            selected, state = sending, "sending"
        elif runnable:
            selected = min(runnable, key=lambda p: (p["next_at"], p["recipient_id"]))
            state = "ready" if selected["state"] == "pending" else "retry"
        else:
            selected = next(
                (
                    p
                    for desired in ("uncertain", "failed", "oversize")
                    for p in heads
                    if p["state"] == desired
                ),
                heads[0],
            )
            state = (
                selected["state"] if selected["state"] in {"uncertain", "failed", "oversize"} else "held"
            )
        error = "telegram_route_changed" if state == "held" else selected["error"]
        self.conn.execute(
            "UPDATE jobs SET state=?,attempts=?,next_at=?,error=?,updated=? WHERE id=?",
            (state, selected["attempts"], selected["next_at"], error, now, job_id),
        )
        return False

    def next_recipient_part(self, job_id, now):
        candidates = [
            p
            for p in self._heads(job_id)
            if not p["held"] and p["state"] in {"pending", "retry"} and p["next_at"] <= now
        ]
        # Deliver each part to all recipients before proceeding, which frees
        # that physical part once its final recipient has confirmed it.
        result = min(candidates, key=lambda p: (p["number"], p["recipient_id"]), default=None)
        if result:
            result["topic_id"] = result["topic_id"] or None
        return result

    def recipient_result(
        self, job_id, recipient_id, number, state, *, attempts=0, next_at=0, error=None, message_id=None
    ):
        with self.transaction():
            row = self.one(
                "SELECT p.state FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id WHERE r.job_id=? AND r.id=? AND p.number=?",
                (job_id, recipient_id, number),
            )
            if not row or row["state"] == "sent":
                raise RuntimeError("delivery_state_conflict")
            if state == "uncertain":
                self._mark_recipient_state()
            self.conn.execute(
                "UPDATE recipient_parts SET state=?,attempts=?,next_at=?,error=?,message_id=? WHERE recipient_id=? AND number=?",
                (state, attempts, next_at, error, message_id, recipient_id, number),
            )
            return self._sync_job(job_id)

    def reconcile_routes(self, route, digest):
        """Hold revoked destinations; never retarget an existing snapshot."""
        with self.transaction():
            for table, parent, foreign, unfinished in (
                ("job_recipients", "jobs", "job_id", "p.state NOT IN ('sent','discarded')"),
                ("alert_recipients", "camera_alerts", "alert_id", "p.state!='sent'"),
            ):
                rows = self.all(f"""SELECT r.*,c.chat_id AS override_chat,c.topic_id AS override_topic
                    FROM {table} r JOIN {parent} p ON p.id=r.{foreign} JOIN cameras c ON c.id=p.camera_id
                    WHERE {unfinished}""")
                changed = set()
                for row in rows:
                    allowed = self.effective_routes(row["override_chat"], row["override_topic"], route)
                    # Imported legacy receipts have no bot fingerprint. Bind
                    # them to the verified token at the first startup only;
                    # if no credential can be verified then, later settings
                    # cannot establish which bot previously owned the receipt.
                    pinned = row["token_digest"] or digest or LEGACY_UNVERIFIED
                    destination = (row["chat_id"], row["topic_id"] or None)
                    held = int(
                        not digest or digest != pinned or not self._route_allowed(destination, allowed)
                    )
                    if held != row["held"] or pinned != row["token_digest"]:
                        if held:
                            self._mark_recipient_state()
                        self.conn.execute(
                            f"UPDATE {table} SET held=?,token_digest=? WHERE id=?",
                            (held, pinned, row["id"]),
                        )
                        changed.add(row[foreign])
                for key in changed:
                    if table == "job_recipients":
                        self._sync_job(key)
                    else:
                        self._sync_alert(key)

    def job_recipients(self, job_id):
        return self.all(
            "SELECT id,chat_id,topic_id,held FROM job_recipients WHERE job_id=? ORDER BY id", (job_id,)
        )

    def retry_recipients(self, job_id, recipient_id=None):
        with self.transaction():
            job = self.one("SELECT state FROM jobs WHERE id=?", (job_id,))
            if not job or job["state"] in {"sent", "discarded", "sending", "preparing"}:
                return False
            heads = self._heads(job_id)
            if not heads:
                if recipient_id is not None and not self.one(
                    "SELECT id FROM job_recipients WHERE job_id=? AND id=?", (job_id, recipient_id)
                ):
                    return False
                changed = self.conn.execute(
                    "UPDATE jobs SET state='retry',attempts=0,error=NULL,next_at=0,updated=? WHERE id=? AND state IN ('failed','oversize','retry')",
                    (int(time.time()), job_id),
                ).rowcount
                if changed:
                    self._sync_pre_media_hold(job_id)
                return bool(changed)
            selected = [
                p
                for p in heads
                if p["state"] in {"retry", "failed", "oversize"}
                and (recipient_id is None or p["recipient_id"] == recipient_id)
            ]
            if not selected:
                return False
            self.conn.executemany(
                "UPDATE recipient_parts SET state='pending',attempts=0,next_at=0,error=NULL WHERE recipient_id=? AND number=?",
                [(p["recipient_id"], p["number"]) for p in selected],
            )
            self._sync_job(job_id)
            return True

    def reset_unconfirmed_parts(self, job_id, recipient_id=None):
        """Regenerate media only if no recipient could already have received it."""
        with self.transaction():
            total = self.one("SELECT count(*) AS total FROM job_recipients WHERE job_id=?", (job_id,))[
                "total"
            ]
            if recipient_id is not None and total != 1:
                return False
            if self.one(
                "SELECT 1 FROM parts WHERE job_id=? AND state IN ('sent','sending')", (job_id,)
            ) or self.one(
                """SELECT 1 FROM recipient_parts p JOIN job_recipients r ON r.id=p.recipient_id
                   WHERE r.job_id=? AND p.state IN ('sent','sending','uncertain')""",
                (job_id,),
            ):
                return False
            self.conn.execute(
                "DELETE FROM recipient_parts WHERE recipient_id IN (SELECT id FROM job_recipients WHERE job_id=?)",
                (job_id,),
            )
            self.conn.execute("DELETE FROM parts WHERE job_id=?", (job_id,))
            self.conn.execute(
                "UPDATE jobs SET state='retry',attempts=0,next_at=0,error=NULL,bytes=NULL,updated=? WHERE id=?",
                (int(time.time()), job_id),
            )
            self._sync_pre_media_hold(job_id)
            return True

    def enrich_history(self, rows):
        for job in rows:
            recipients = []
            unknown_total = False
            for row in self.all(
                """SELECT id,chat_id,topic_id,held,token_digest IS NULL AS legacy_import
                   FROM job_recipients WHERE job_id=? ORDER BY id""",
                (job["id"],),
            ):
                parts = self.all(
                    "SELECT * FROM recipient_parts WHERE recipient_id=? ORDER BY number", (row["id"],)
                )
                first = next((p for p in parts if p["state"] != "sent"), None)
                state = first["state"] if first else "sent" if parts else job["state"]
                # Before 0.5.3, explicit discard removed unconfirmed physical
                # part rows. Their count cannot be reconstructed, and surviving
                # receipts do not prove that the entire recording was delivered.
                legacy_discard = row["legacy_import"] and job["state"] == "discarded"
                if legacy_discard:
                    state = "discarded"
                    unknown_total = True
                elif row["held"] and state in {"pending", "retry", "ready", "held"}:
                    state = "held"
                recipients.append(
                    {
                        "id": row["id"],
                        "chat_id": row["chat_id"],
                        "topic_id": row["topic_id"] or None,
                        "state": state,
                        "parts": None if legacy_discard else len(parts),
                        "delivered_parts": sum(p["state"] == "sent" for p in parts),
                        "attempts": first["attempts"] if first else 0,
                        "next_at": first["next_at"] if first else 0,
                        "error": "telegram_route_changed"
                        if state == "held"
                        else first["error"]
                        if first
                        else None,
                        "uncertain_part": first["number"]
                        if first and first["state"] == "uncertain"
                        else None,
                    }
                )
            if unknown_total:
                job["parts"] = None
            if job["state"] == "held":
                job["error"] = "telegram_route_changed"
            job.update(
                recipients=recipients,
                recipient_count=len(recipients),
                delivered_recipients=sum(r["state"] == "sent" for r in recipients),
                delivery_parts=None if unknown_total else sum(r["parts"] for r in recipients),
                delivered_delivery_parts=sum(r["delivered_parts"] for r in recipients),
            )
        return rows

    def next_alert(self, now, route, digest):
        alert = self.one(
            """SELECT a.*,coalesce(nullif(c.label,''),c.name) AS name,c.chat_id AS override_chat,c.topic_id AS override_topic
            FROM camera_alerts a JOIN cameras c ON c.id=a.camera_id
            WHERE a.state='pending' AND a.next_at<=? AND coalesce(c.chat_id,?) IS NOT NULL
            ORDER BY a.id LIMIT 1""",
            (now, route.get("chat_id")),
        )
        if not alert:
            return None
        aid = alert["id"]
        with self.transaction():
            if not self.one("SELECT 1 FROM alert_recipients WHERE alert_id=?", (aid,)):
                destinations = self.effective_routes(
                    alert["override_chat"], alert["override_topic"], route
                )
                if not destinations:
                    return None
                if len(destinations) > 1:
                    self._mark_multi_route()
                self.conn.executemany(
                    "INSERT INTO alert_recipients(alert_id,chat_id,topic_id,token_digest,attempts,next_at) VALUES (?,?,?,?,?,?)",
                    [
                        (aid, chat, topic or 0, digest, alert["attempts"], alert["next_at"])
                        for chat, topic in destinations
                    ],
                )
            result = self.one(
                "SELECT * FROM alert_recipients WHERE alert_id=? AND held=0 AND state IN ('pending','retry') AND next_at<=? ORDER BY id LIMIT 1",
                (aid, now),
            )
            if not result:
                self._sync_alert(aid)
                return None
            return {
                **alert,
                "recipient_id": result["id"],
                "chat_id": result["chat_id"],
                "topic_id": result["topic_id"] or None,
                "attempts": result["attempts"],
            }

    def _sync_alert(self, alert_id):
        rows = self.all("SELECT * FROM alert_recipients WHERE alert_id=?", (alert_id,))
        if not rows:
            return
        sending = next((r for r in rows if r["state"] == "sending"), None)
        runnable = [r for r in rows if not r["held"] and r["state"] in {"pending", "retry"}]
        if sending:
            state, selected = "sending", sending
        elif runnable:
            state, selected = "pending", min(runnable, key=lambda r: (r["next_at"], r["id"]))
        elif all(r["state"] == "sent" for r in rows):
            state, selected = "sent", rows[0]
        else:
            selected = next(
                (r for wanted in ("uncertain", "failed") for r in rows if r["state"] == wanted),
                next(r for r in rows if r["state"] != "sent"),
            )
            state = selected["state"] if selected["state"] in {"uncertain", "failed"} else "held"
        self.conn.execute(
            "UPDATE camera_alerts SET state=?,attempts=?,next_at=? WHERE id=?",
            (state, selected["attempts"], selected["next_at"], alert_id),
        )

    def alert_result(
        self, alert_id, recipient_id, state, *, attempts=0, next_at=0, error=None, message_id=None
    ):
        with self.transaction():
            if state == "uncertain":
                self._mark_recipient_state()
            self.conn.execute(
                "UPDATE alert_recipients SET state=?,attempts=?,next_at=?,error=?,message_id=? WHERE id=? AND alert_id=? AND state!='sent'",
                (state, attempts, next_at, error, message_id, recipient_id, alert_id),
            )
            self._sync_alert(alert_id)
