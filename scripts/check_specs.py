#!/usr/bin/env python3
"""Count spec lines, excluding fenced Mermaid diagrams; enforce the shared budget."""

from pathlib import Path
import re

LIMIT = 2500
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
QUOTE = re.compile(r"^ {0,3}>[ \t]?")


def count_lines(markdown: str) -> tuple[int, int]:
    """Return raw and charged lines; reject unclosed fenced blocks."""
    lines = markdown.splitlines()
    charged = 0
    fence = None
    fence_depth = 0
    mermaid = False
    for line in lines:
        depth = 0
        while match := QUOTE.match(line):
            line = line[match.end():]
            depth += 1
        if fence is not None and depth < fence_depth:
            raise ValueError("unclosed fenced block at end of block quote")
        if fence is None:
            match = FENCE.fullmatch(line)
            if match and not (match[1][0] == "`" and "`" in match[2]):
                fence = match[1]
                fence_depth = depth
                mermaid = match[2].strip() == "mermaid"
            charged += not mermaid
        else:
            charged += not mermaid
            if depth == fence_depth and re.fullmatch(
                r" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*", line
            ):
                fence = None
                mermaid = False
    if fence is not None:
        raise ValueError("unclosed fenced block")
    return len(lines), charged


def check_specs(root: Path) -> int:
    total_raw = total_charged = 0
    paths = sorted(root.rglob("*.md"))
    if not paths:
        print(f"No Markdown specs found in {root}")
        return 1
    for path in paths:
        try:
            raw, charged = count_lines(path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as error:
            print(f"{path.relative_to(root)}: {error}")
            return 1
        print(f"{path.relative_to(root)}: {charged} counted / {raw} raw")
        total_raw += raw
        total_charged += charged
    print(f"Total: {total_charged}/{LIMIT} counted lines ({total_raw} raw)")
    if total_charged > LIMIT:
        print(f"Spec budget exceeded by {total_charged - LIMIT} lines. Consolidate before adding more.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(check_specs(Path(__file__).resolve().parents[1] / "specs"))
