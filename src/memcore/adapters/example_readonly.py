"""Synthetic, read-only adapter. Rebuild restores only its in-memory view."""
from __future__ import annotations

import json


class ExampleReadonlyAdapter:
    name = "example_readonly"

    def __init__(self, paths, config):
        self.snapshot = config.get("snapshot_path", paths.state_dir / "example_snapshot.json")
        self._items = None

    def list_known_items(self):
        if self._items is None:
            items = json.loads(self.snapshot.read_text(encoding="utf-8"))["items"]
            if not isinstance(items, list) or not all(isinstance(i, dict) and isinstance(i.get("title"), str)
                                                       for i in items):
                raise ValueError("Invalid example items")
            self._items = items
        return [dict(item) for item in self._items]

    def render_session_widget(self, max_chars=1200):
        return ("# Example\n" + "\n".join(i["title"] for i in self.list_known_items()))[:max_chars]

    def validate_structured_hints(self, hints):
        titles = {i["title"] for i in self.list_known_items()}
        return [h["title"] for h in hints if h.get("title") in titles]

    def restore_from_snapshot(self):
        self._items = None
        return {"restored": True, "count": len(self.list_known_items()), "read_only": True}
