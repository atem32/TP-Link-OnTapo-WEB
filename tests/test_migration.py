import sqlite3
from pathlib import Path

from tapo_bridge.db import DB


def test_additive_migration_preserves_baseline_and_delivery(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    baseline = Path(__file__).parents[1] / "tapo_bridge/migrations/001_initial.sql"
    with sqlite3.connect(path) as old:
        old.executescript(baseline.read_text() + "\nPRAGMA user_version=1;")
        old.execute(
            "INSERT INTO cameras(id,device_id,host,name,model) VALUES (1,'fixture','old','Door','C520WS')"
        )
        old.execute("INSERT INTO delivered VALUES (1,100)")
        old.execute("INSERT INTO config VALUES ('settings','{\"poll_seconds\":47}')")
    for start in [200, 300]:
        upgraded = DB(path)
        assert upgraded.get("schema:002_camera_client")
        assert upgraded.one("PRAGMA user_version")["user_version"] == 1
        assert upgraded.settings().poll_seconds == 47
        with upgraded.transaction():
            upgraded.conn.execute("INSERT INTO delivered VALUES (1,?)", (start,))
        upgraded.close()
    with sqlite3.connect(path) as previous:
        assert previous.execute("PRAGMA user_version").fetchone()[0] == 1
        assert previous.execute("SELECT start FROM delivered ORDER BY start").fetchall() == [
            (100,),
            (200,),
            (300,),
        ]
