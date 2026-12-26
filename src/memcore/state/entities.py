"""Explicit named-entity registry with strict generic-word blocklist (V4 Hard Invariant #3)."""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class EntityValidationError(ValueError):
    """Raised when an entity definition violates the generic-word blocklist or schema."""


GENERIC_ENTITY_BLOCKLIST: frozenset[str] = frozenset(
    {
        "核心", "主线", "优化", "实验", "矩阵", "算法", "个人", "状态",
        "代码", "测试", "项目", "系统", "架构", "工程", "开发", "性能",
        "方案", "计划", "工具", "脚本", "数据", "文件", "模型", "前端",
        "后端", "笔记", "博客", "比赛", "课程", "技术", "函数", "模块",
        "矩阵库", "大整数库", "记忆库", "标准库", "专业课笔记站",
        "编译原理", "计组", "计算机组成原理", "操作系统", "数据结构", "计算机网络",
        "c++", "c++17", "c++20", "c++23", "python", "rust", "java", "golang",
        "risc-v", "riscv", "x86", "x86_64", "arm64", "simd", "cmake",
        "linux", "macos", "markdown", "sqlite", "katex", "pagefind", "nginx",
        "codex", "claude", "claude code", "antigravity", "cursor", "windsurf",
        "gemini", "deepseek", "openai", "xv6", "ostep", "csapp",
    }
)

ASCII_TERM_RE = re.compile(r"^[A-Za-z0-9_.\- /]+$")
ENTITY_ID_RE = re.compile(r"^ent_[a-z0-9_]{2,48}$")


@dataclass(frozen=True)
class EntitySpec:
    entity_id: str
    name: str
    aliases: tuple[str, ...]
    anchors: tuple[str, ...]
    workspace_globs: tuple[str, ...]


def _validate_term(term: str, field: str, entity_id: str) -> str:
    cleaned = str(term or "").strip()
    if len(cleaned) < 2:
        raise EntityValidationError(f"{entity_id}.{field}: term too short ({cleaned!r})")
    if cleaned.lower() in GENERIC_ENTITY_BLOCKLIST:
        raise EntityValidationError(
            f"{entity_id}.{field}: generic blocklisted term rejected ({cleaned!r})"
        )
    return cleaned


def _compile_term_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(term)
    if ASCII_TERM_RE.match(term):
        # Boundary-safe match for ASCII identifiers/aliases (e.g. "DSH" must not match "radish")
        prefix = r"(?<![A-Za-z0-9_])" if term[0].isalnum() or term[0] == "_" else ""
        suffix = r"(?![A-Za-z0-9_])" if term[-1].isalnum() or term[-1] == "_" else ""
        return re.compile(f"{prefix}{escaped}{suffix}", re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE)


class EntityRegistry:
    """Validated registry of explicit named entities, technical anchors, and workspace globs."""

    def __init__(self, specs: Sequence[EntitySpec]) -> None:
        self._by_id: dict[str, EntitySpec] = {}
        self._patterns: list[tuple[str, tuple[re.Pattern[str], ...]]] = []

        for spec in specs:
            if not ENTITY_ID_RE.match(spec.entity_id):
                raise EntityValidationError(f"Invalid entity_id format: {spec.entity_id!r}")
            if spec.entity_id in self._by_id:
                raise EntityValidationError(f"Duplicate entity_id: {spec.entity_id!r}")

            val_aliases = tuple(_validate_term(t, "aliases", spec.entity_id) for t in spec.aliases)
            val_anchors = tuple(_validate_term(t, "anchors", spec.entity_id) for t in spec.anchors)
            val_globs = tuple(str(g).strip() for g in spec.workspace_globs if str(g).strip())
            if not val_aliases and not val_anchors:
                raise EntityValidationError(f"{spec.entity_id}: must declare at least one alias or anchor")

            clean_spec = EntitySpec(
                entity_id=spec.entity_id,
                name=str(spec.name or spec.entity_id).strip(),
                aliases=val_aliases,
                anchors=val_anchors,
                workspace_globs=val_globs,
            )
            self._by_id[clean_spec.entity_id] = clean_spec
            compiled = tuple(_compile_term_pattern(t) for t in (*val_aliases, *val_anchors))
            self._patterns.append((clean_spec.entity_id, compiled))

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EntityRegistry:
        entries = raw.get("entities") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            raise EntityValidationError("entities.json must contain an 'entities' list")
        specs: list[EntitySpec] = []
        for item in entries:
            if not isinstance(item, dict):
                raise EntityValidationError("Each entity entry must be an object")
            specs.append(
                EntitySpec(
                    entity_id=str(item.get("entity_id") or "").strip(),
                    name=str(item.get("name") or "").strip(),
                    aliases=tuple(item.get("aliases") or ()),
                    anchors=tuple(item.get("anchors") or ()),
                    workspace_globs=tuple(item.get("workspace_globs") or ()),
                )
            )
        return cls(specs)

    @classmethod
    def from_file(cls, path: Path) -> EntityRegistry:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(data)

    @property
    def entities(self) -> list[EntitySpec]:
        return list(self._by_id.values())

    def get(self, entity_id: str) -> EntitySpec | None:
        return self._by_id.get(entity_id)

    def match_text(self, text: str) -> list[str]:
        """Return deterministic list of entity_ids matched by exact alias/anchor boundaries."""
        if not text:
            return []
        matched: list[str] = []
        for eid, pats in self._patterns:
            if any(p.search(text) for p in pats):
                matched.append(eid)
        return matched

    def match_evidence(self, text: str) -> list[dict[str, str]]:
        """Report the exact registered aliases and anchors using match_text boundaries."""
        hits = []
        for eid, patterns in self._patterns:
            spec = self._by_id[eid]
            for i, pattern in enumerate(patterns):
                match = pattern.search(text)
                if match:
                    kind = "alias" if i < len(spec.aliases) else "anchor"
                    hits.append(dict(entity_id=eid, kind=kind, term=match.group()))
        return hits

    def match_workspace(self, workspace_paths: Sequence[str]) -> list[str]:
        """Return deterministic list of entity_ids whose workspace_globs match any path."""
        if not workspace_paths:
            return []
        norm_paths = [str(p).strip().lower().rstrip("/") for p in workspace_paths if str(p).strip()]
        if not norm_paths:
            return []
        matched: list[str] = []
        for eid, spec in self._by_id.items():
            if not spec.workspace_globs:
                continue
            for wp in norm_paths:
                if any(
                    fnmatch.fnmatch(wp, g.lower().rstrip("/")) or fnmatch.fnmatch(wp, g.lower().rstrip("/") + "/*")
                    for g in spec.workspace_globs
                ):
                    matched.append(eid)
                    break
        return matched

    def match_all(self, text: str, workspace_paths: Sequence[str] = ()) -> list[str]:
        seen: list[str] = []
        for eid in (*self.match_text(text), *self.match_workspace(workspace_paths)):
            if eid not in seen:
                seen.append(eid)
        return seen
