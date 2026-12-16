"""Textual comparisons of stored document versions."""
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import zip_longest
import re


def paragraphs(text: str) -> list[str]:
    # Preserve Markdown headings and paragraph boundaries; unwrap soft lines.
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    blocks = re.split(r"\n\s*\n", text.strip())
    result = []
    for block in blocks:
        lines = []
        for line in block.splitlines():
            line = re.sub(r"[ \t]+", " ", line.strip())
            if not line:
                continue
            if re.match(r"^(#{1,6}\s|[-*+]\s|\d+\.\s|>|\||```)", line):
                lines.append(line)
            elif lines and not re.match(r"^(#{1,6}\s|[-*+]\s|\d+\.\s|>|\||```)", lines[-1]):
                lines[-1] += " " + line
            else:
                lines.append(line)
        result.extend(lines)
    return result


def word_parts(before: str, after: str) -> tuple[list[dict], list[dict]]:
    a = re.findall(r"\s+|\w+|[^\w\s]", before)
    b = re.findall(r"\s+|\w+|[^\w\s]", after)
    # Bound quadratic matching for very long paragraphs.
    if len(a) * len(b) > 250_000:
        return [{"text": before, "changed": True}], [{"text": after, "changed": True}]
    left, right = [], []
    for tag, i, j, k, l in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if i != j:
            left.append({"text": "".join(a[i:j]), "changed": tag != "equal"})
        if k != l:
            right.append({"text": "".join(b[k:l]), "changed": tag != "equal"})
    return left, right


def compare_text(before: str, after: str) -> dict:
    a, b = paragraphs(before), paragraphs(after)
    rows = []
    counts = {"added": 0, "removed": 0, "changed": 0}
    # For very large inputs, preserve the common prefix and suffix.
    matcher = SequenceMatcher(None, a, b, autojunk=True)
    if len(a) * len(b) > 4_000_000:
        # Prefix/suffix trimming keeps the fallback linear and deterministic.
        start = 0
        while start < min(len(a), len(b)) and a[start] == b[start]:
            start += 1
        end = 0
        while end < min(len(a), len(b)) - start and a[-1-end] == b[-1-end]:
            end += 1
        ops = []
        if start:
            ops.append(("equal", 0, start, 0, start))
        ai, bi = len(a)-end, len(b)-end
        if start < ai or start < bi:
            ops.append(("replace", start, ai, start, bi))
        if end:
            ops.append(("equal", ai, len(a), bi, len(b)))
    else:
        ops = matcher.get_opcodes()
    for tag, i, j, k, l in ops:
        if tag == "equal":
            for x, y in zip(range(i, j), range(k, l)):
                rows.append({"type": "equal", "old_line": x+1, "new_line": y+1,
                             "old": [{"text": a[x], "changed": False}],
                             "new": [{"text": b[y], "changed": False}]})
            continue
        for x, y in zip_longest(range(i, j), range(k, l)):
            if x is None:
                kind, left, right = "added", [], [{"text": b[y], "changed": True}]
            elif y is None:
                kind, left, right = "removed", [{"text": a[x], "changed": True}], []
            else:
                kind = "changed"
                left, right = word_parts(a[x], b[y])
            counts[kind] += 1
            rows.append({"type": kind, "old_line": x+1 if x is not None else None,
                         "new_line": y+1 if y is not None else None, "old": left, "new": right})
    total = len(rows)
    return {"rows": rows, "counts": counts, "extent": round(100 * sum(counts.values()) / total) if total else 0}


@lru_cache(maxsize=16)
def _cached_compare(before: str, after: str) -> dict:
    return compare_text(before, after)


def compare_versions_text(before: str, after: str) -> dict:
    # Content is part of the key, so even repaired historical files invalidate it.
    if len(before) + len(after) <= 100_000:
        return _cached_compare(before, after)
    return compare_text(before, after)
