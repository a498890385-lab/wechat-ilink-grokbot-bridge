"""Split outbound text on UTF-8 byte boundaries without dropping characters."""

from __future__ import annotations


def chunk_text(text: str, limit_bytes: int = 1800) -> list[str]:
    """Split ``text`` into pieces whose UTF-8 size is at most ``limit_bytes``.

    A newline or space in the latter half of a full window is preferred.
    A single character that is itself larger than the limit is emitted alone
    so the loop always advances. Concatenating the pieces reproduces ``text``.
    """
    if limit_bytes < 1:
        raise ValueError("chunk limit must be positive")
    if text == "":
        return []
    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        size = 0
        end = start
        last_break: int | None = None
        while end < length:
            char = text[end]
            char_bytes = len(char.encode("utf-8"))
            if size + char_bytes > limit_bytes and end > start:
                break
            size += char_bytes
            end += 1
            if char in "\n " and end > start + 1:
                last_break = end
            if size >= limit_bytes:
                break
        if (
            end < length
            and last_break is not None
            and last_break > start
            and last_break - start >= max(1, (end - start) // 2)
        ):
            end = last_break
        if end == start:
            end = start + 1
        chunks.append(text[start:end])
        start = end
    return chunks
