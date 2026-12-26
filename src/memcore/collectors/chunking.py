"""Keep a user turn and its replies atomic, including Takeout pairs sharing a position."""
from dataclasses import replace

from memcore.collectors.models import _format_turns_block


def native_ranges(batch):
    start = 0
    cursors = batch.turn_cursors
    for i, (_, role, _) in enumerate(batch.turns):
        if i and role == "user" and cursors and cursors[i][1] != cursors[i - 1][1]:
            yield start, i
            start = i
    if batch.turns:
        yield start, len(batch.turns)


def portion(batch, start, end):
    turns = batch.turns[start:end]
    cursors = batch.turn_cursors[start:end] if batch.turn_cursors else None
    last = end == len(batch.turns)
    stamp, line = cursors[-1] if cursors else (0, batch.last_line)
    gemini = batch.source_type == "gemini"
    notes = batch.extra_notes if start == 0 else None
    return replace(batch, turns=turns, turn_cursors=cursors, extra_notes=notes,
                   formatted_text=_format_turns_block(turns, batch.source_type, batch.project, extra_notes=notes),
                   last_line=batch.last_line if last else line,
                   cursor_mtime=None if last else (stamp if gemini else 0.0),
                   cursor_size=None if last else (line if gemini else 0))


def atomic_batches(batch, limit):
    """Pack only complete native units. An oversized unit goes to the Stage 1 planner intact."""
    if len(batch.formatted_text) <= limit:
        yield batch
        return
    start = 0
    used = 0
    for left, right in native_ranges(batch):
        size = len(portion(batch, left, right).formatted_text)
        if left > start and used + size > limit:
            yield portion(batch, start, left)
            start, used = left, 0
        used += size
    if start < len(batch.turns):
        yield portion(batch, start, len(batch.turns))


def split_batch(batch, limit):
    """Bounded display API. Intermediate fragments carry no newly committable cursor."""
    previous = 0
    for unit in atomic_batches(batch, limit):
        if len(unit.formatted_text) <= limit:
            yield unit
        else:
            for i, (ts, role, message) in enumerate(unit.turns):
                header = _format_turns_block([(ts, role, "")], unit.source_type, unit.project)
                room = limit - len(header)
                if room <= 0:
                    raise ValueError("Batch limit cannot fit turn header")
                for offset in range(0, len(message), room):
                    turns = [(ts, role, message[offset:offset + room])]
                    last = i == len(unit.turns) - 1 and offset + room >= len(message)
                    yield replace(unit, turns=turns, continues=not last,
                                  turn_cursors=unit.turn_cursors[i:i+1] if unit.turn_cursors else None,
                                  formatted_text=_format_turns_block(turns, unit.source_type, unit.project),
                                  last_line=unit.last_line if last else previous,
                                  cursor_mtime=unit.cursor_mtime if last else 0.0,
                                  cursor_size=unit.cursor_size if last else 0)
        previous = unit.last_line
