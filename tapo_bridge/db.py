import json
import logging
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

from .alarms import AlarmInterval, intervals, matches
from .config import CameraConfig, Settings
from .errors import BridgeError

log = logging.getLogger("tapo_bridge")
PAGE_SIZE = 50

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
        # These extensions leave the baseline readable by 0.1.0, including
        # deliveries added after upgrading. Their own markers are transactional.
        for extension in sorted(migrations.glob("0[0-9][0-9]_*.sql")):
            if extension.name.startswith("001_"):
                continue
            marker = f"schema:{extension.stem}"
            if not self.get(marker):
                self.conn.executescript(
                    f"BEGIN IMMEDIATE;\n{extension.read_text()}\n"
                    f"INSERT INTO config VALUES ('{marker}', 'true');\nCOMMIT;"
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

    def next_job(self, now, global_chat, cloud_ready):
        return self.one(
            """SELECT j.*,c.device_id,c.host,c.model,c.timezone,coalesce(nullif(c.label,''),c.name) AS camera,
                      c.chat_id AS override_chat,c.topic_id AS override_topic
               FROM jobs j JOIN cameras c ON c.id=j.camera_id
               WHERE j.state IN ('pending','retry','ready') AND j.next_at<=?
               AND c.present=1 AND (c.enabled=1 OR j.manual=1) AND coalesce(j.chat_id,c.chat_id,?) IS NOT NULL
               AND (? OR EXISTS(SELECT 1 FROM parts WHERE job_id=j.id))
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
            return bool(
                self.conn.execute(
                    """UPDATE jobs SET state='retry',attempts=0,error=NULL,next_at=0,updated=?
                   WHERE id=? AND state IN ('failed','oversize','retry')""",
                    (int(time.time()), job_id),
                ).rowcount
            )

    def discard(self, job_id):
        with self.transaction():
            changed = self.conn.execute(
                """UPDATE jobs SET state='discarded',updated=? WHERE id=?
                   AND state IN ('failed','oversize')""",
                (int(time.time()), job_id),
            ).rowcount
            if changed:
                self.conn.execute(
                    "INSERT OR IGNORE INTO delivered SELECT camera_id,start FROM jobs WHERE id=?",
                    (job_id,),
                )
                self.conn.execute("DELETE FROM parts WHERE job_id=? AND state!='sent'", (job_id,))
            return bool(changed)

    def recover_uncertain(self, job_id, *, received):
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
            self.conn.execute("DELETE FROM camera_alerts WHERE at<? AND state!='pending'", (before,))
            self.conn.execute(
                "DELETE FROM jobs WHERE updated<? AND state IN ('sent','discarded')", (before,)
            )
            self.conn.execute("DELETE FROM observations WHERE first_seen<?", (before,))
