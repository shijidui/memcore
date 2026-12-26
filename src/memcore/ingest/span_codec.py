"""Fragments identify evidence, never completion. Offsets count sanitized code points."""
from dataclasses import replace
from hashlib import sha256
import re

SUFFIX = re.compile(r"~v1\.([0-9a-f]{16})\.(\d+)\.(\d+)-(\d+)$")


def fragment_slices(sl, limit):
    from memcore.ingest.slicer import format_slice_text

    seen = {}
    for turn in sl.turns:
        index = seen.get(turn.line_no, 0)
        seen[turn.line_no] = index + 1
        digest = sha256((turn.role + "\0" + turn.text).encode()).hexdigest()[:16]
        base = f"{sl.source_key}@L{turn.line_no}-L{turn.line_no}~v1.{digest}.{index}."
        empty = replace(turn, text="")
        overhead = len(format_slice_text(sl.source_key, base + "0-0", [], [empty]))
        width = min(4000, limit - overhead - 2 * len(str(len(turn.text))))
        if width < 1:
            raise ValueError("Fragment header exceeds request capacity")
        for start in range(0, len(turn.text), width):
            part = replace(turn, text=turn.text[start:start + width])
            tag = base + f"{start}-{start + len(part.text)}"
            body = format_slice_text(sl.source_key, tag, [], [part])
            day = turn.ts[:10] or sl.start_date
            yield replace(sl, start_line=turn.line_no, end_line=turn.line_no,
                          start_date=day, end_date=day, context_turns=(), turns=(part,),
                          formatted_text=body, span_tag=tag, fragments=())


def fragment_order(tag):
    match = SUFFIX.search(tag)
    if match:
        return (tag[:match.start()], match[1], int(match[2]), int(match[3]), int(match[4]))
    return None
