"""Line-limited text pages with resumable Unicode character offsets."""

from itertools import islice


def read_text_page(text: str, *, offset: int, limit: int | None, max_chars: int,
                   char_offset: int | None = None) -> dict:
    lines = text.splitlines(keepends=True)
    if char_offset is None:
        first_line_start = sum(map(len, islice(lines, min(offset, len(lines)))))
        start = first_line_start
    else:
        if not 0 <= char_offset <= len(text):
            raise ValueError("char_offset is outside the file")
        start = char_offset
        first_line_start = 0
        offset = len(lines)
        for index, line in enumerate(lines):
            if first_line_start + len(line) > start:
                offset = index
                break
            first_line_start += len(line)

    stop = min(len(text), start + max(1, max_chars))
    if limit is not None and offset + limit < len(lines):
        # A character cursor can point into the middle of the first line.
        window_size = sum(map(len, islice(lines, offset, offset + limit)))
        stop = min(stop, first_line_start + window_size)
    content = text[start:stop]
    return {
        "content": content,
        "chars": len(content),
        "start_line": offset + 1,
        "end_line": min(len(lines), offset + len(content.splitlines())),
        "total_lines": len(lines),
        "start_char": start,
        "next_char_offset": stop if stop < len(text) else None,
        "truncated": stop < len(text),
    }
