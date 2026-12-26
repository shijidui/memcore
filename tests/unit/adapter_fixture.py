"""Synthetic external SQLite adapter for isolated disaster recovery tests."""
import json

from memcore.adapters.trust import approval_record
from memcore.config import atomic_write_text


SOURCE = '''import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from memcore.config import connect_sqlite_ro
from memcore.platform.fs_acl import restrict_private


class Tickets:
    name = "tickets"

    def __init__(self, paths, config):
        self.db = config["db_path"]
        self.snapshot = config["snapshot_path"]

    def prepare_session(self):
        self.items = self.list_known_items()

    def list_known_items(self):
        if not self.db.exists():
            return json.loads(self.snapshot.read_text(encoding="utf-8"))["items"]
        with closing(connect_sqlite_ro(self.db)) as conn:
            return [dict(title=row[0]) for row in conn.execute("SELECT title FROM tickets")]

    def render_session_widget(self, max_chars=1200):
        return ("# Tickets " + self.items[0]["title"])[:max_chars]

    def validate_structured_hints(self, hints):
        titles = {item["title"] for item in self.items}
        return ["review " + h["title"] for h in hints if h.get("title") in titles]

    def restore_from_snapshot(self):
        if self.db.exists():
            return {"reason": "db_already_exists"}
        items = self.list_known_items()
        with TemporaryDirectory(dir=self.db.parent) as tmp:
            staged = Path(tmp) / self.db.name
            with closing(sqlite3.connect(staged)) as conn, conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE tickets(title TEXT NOT NULL UNIQUE)")
                conn.executemany("INSERT INTO tickets VALUES (?)", [(item.get("title"),) for item in items])
            restrict_private(staged)
            os.link(staged, self.db)
        return {"restored": True, "count": len(items)}
'''


def approve_tickets(v, source):
    record = approval_record("tickets", source, "tickets:Tickets")
    trust = v.index_dir / "trusted_adapters.json"
    atomic_write_text(trust, json.dumps({"tickets": record}))
    return trust


def install_tickets(v, source, code=SOURCE):
    source.write_text(code, encoding="utf-8")
    v.config_toml.write_text(
        '[adapters.tickets]\ndb_path="tickets.sqlite"\nsnapshot_path="state/tickets.json"\n',
        encoding="utf-8",
    )
    snapshot = v.state_dir / "tickets.json"
    atomic_write_text(snapshot, json.dumps({"items": [{"title": "sample-ticket"}]}))
    approve_tickets(v, source)
    return v.root / "tickets.sqlite", snapshot
