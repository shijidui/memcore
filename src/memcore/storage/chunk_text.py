"""Shared objective and display text for indexing and lightweight retrieval."""

def compose_searchable_text(title: str, fact: str) -> str:
    """Objective-only text for vector embedding and FTS5 indexing (strictly excludes inference)."""
    return " ".join(part.strip() for part in (title, fact) if part and part.strip()).strip()


def render_chunk_display(title: str, fact: str, inference: str = "") -> str:
    """Reconstruct human-readable display text preserving bold title and inference."""
    parts: list[str] = []
    t = (title or "").strip()
    f = (fact or "").strip()
    inf = (inference or "").strip()
    if t:
        parts.append(f"**{t}**")
    if f:
        parts.append(f)
    if inf:
        parts.append(inf)
    return " ".join(parts).strip()
