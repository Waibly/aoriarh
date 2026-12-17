import re

import tiktoken

from app.rag.config import CHUNK_OVERLAP, CHUNK_SIZE, MAX_INDEXED_CHUNK_TOKENS

# A table row longer than the chunk budget stays whole up to this size.
TABLE_ROW_MAX_TOKENS = MAX_INDEXED_CHUNK_TOKENS // 2

# Legal article patterns (no Markdown headings — those are handled by Strategy 2)
ARTICLE_PATTERN = re.compile(
    r"(?m)^(?="
    r"(?:Art(?:icle)?\.?\s*[LRD]?\d[\d.\-]*)"  # Article L1234-5, Art. R123
    r"|(?:Section\s+\d+)"
    r"|(?:Chapitre\s+[IVXLCDM]+)"
    r"|(?:Titre\s+[IVXLCDM]+)"
    r")"
)

MARKDOWN_HEADING_PATTERN = re.compile(r"(?m)^(?=#{1,4}\s)")

# A markdown table starts with a header row "| ... |" followed by a
# separator row "| --- | --- |". Used to detect table blocks so the
# chunker can treat them atomically (cf. _chunk_by_sentences).
_TABLE_HEAD = re.compile(r"^\s*\|.*\|\s*\n\s*\|[\s:|-]+\|", re.MULTILINE)


def contains_markdown_table(text: str) -> bool:
    """Cheap detector — used both for chunking and for the has_table flag
    propagated to Qdrant payload metadata."""
    return bool(_TABLE_HEAD.search(text))


_TABLE_ROW = re.compile(r"^\s*\|")
_TABLE_SEPARATOR = re.compile(r"^\s*\|(?:\s*:?-+:?\s*\|)+\s*$")


def split_markdown_table_block(
    text: str, enc, max_tokens: int, row_max_tokens: int | None = None
) -> list[str]:
    """Split a block holding Markdown tables into pieces of at most ``max_tokens``.

    Tables are cut between rows only, and every table piece starts with the
    table's header row and separator, so each piece stays a readable table.
    Every row appears exactly once, in order. Text around the tables keeps its
    order and is split on sentence boundaries if needed. A block that already
    fits is returned unchanged.

    A single row longer than ``max_tokens`` stays whole in its own piece, with
    the header, up to ``row_max_tokens``; only a row beyond that is cut.
    """
    row_max = max(max_tokens, row_max_tokens or max_tokens)
    if len(enc.encode(text, disallowed_special=())) <= max_tokens:
        return [text]

    def count(value: str) -> int:
        return len(enc.encode(value, disallowed_special=()))

    lines = text.split("\n")
    segments: list[tuple[str, ...]] = []
    buffer: list[str] = []
    i = 0
    while i < len(lines):
        if (
            i + 1 < len(lines)
            and _TABLE_ROW.match(lines[i])
            and _TABLE_SEPARATOR.match(lines[i + 1])
        ):
            if buffer:
                segments.append(("text", "\n".join(buffer)))
                buffer = []
            header, separator = lines[i], lines[i + 1]
            i += 2
            rows: list[str] = []
            while i < len(lines) and _TABLE_ROW.match(lines[i]):
                rows.append(lines[i])
                i += 1
            segments.append(("table", header, separator, *rows))
        else:
            buffer.append(lines[i])
            i += 1
    if buffer:
        segments.append(("text", "\n".join(buffer)))

    def pack_lines(value: str) -> list[str]:
        # Text and header-less pipe rows: cut between lines, never inside a row.
        packed: list[str] = []
        current_lines: list[str] = []
        current_count = 0
        for line in value.split("\n"):
            line_tokens = count(line + "\n")
            if current_lines and current_count + line_tokens > max_tokens:
                packed.append("\n".join(current_lines))
                current_lines, current_count = [], 0
            if line_tokens > max_tokens:
                if _TABLE_ROW.match(line) and line_tokens <= row_max:
                    packed.append(line)
                else:
                    packed.extend(force_split_on_boundary(line, enc, max_tokens, overlap=0))
                continue
            current_lines.append(line)
            current_count += line_tokens
        if current_lines:
            packed.append("\n".join(current_lines))
        return [piece.strip("\n") for piece in packed if piece.strip()]

    pieces: list[str] = []
    for segment in segments:
        if segment[0] == "text":
            pieces.extend(pack_lines(segment[1]))
            continue
        head = f"{segment[1]}\n{segment[2]}"
        rows = list(segment[3:])
        head_tokens = count(head + "\n")
        if head_tokens * 2 > max_tokens:
            # A header this long leaves no room for rows: it stays with its
            # separator in its own piece, rows follow without repeating it.
            pieces.extend([head] if head_tokens <= row_max else pack_lines(head))
            if rows:
                pieces.extend(pack_lines("\n".join(rows)))
            continue
        if not rows:
            pieces.append(head)
            continue
        current: list[str] = []
        current_tokens = head_tokens
        for row in rows:
            row_tokens = count(row + "\n")
            if current and current_tokens + row_tokens > max_tokens:
                pieces.append(head + "\n" + "\n".join(current))
                current, current_tokens = [], head_tokens
            if head_tokens + row_tokens > max_tokens:
                if current:
                    pieces.append(head + "\n" + "\n".join(current))
                    current, current_tokens = [], head_tokens
                if head_tokens + row_tokens <= row_max:
                    pieces.append(head + "\n" + row)
                    continue
                # A row longer than any chunk: keep the header on each part.
                for part in force_split_on_boundary(row, enc, row_max - head_tokens, overlap=0):
                    pieces.append(head + "\n" + part)
                continue
            current.append(row)
            current_tokens += row_tokens
        if current:
            pieces.append(head + "\n" + "\n".join(current))
    return pieces


# A real sentence or legal-clause end: . ! ? ; preceded by at least two
# lowercase letters. The lowercase guard avoids cutting on legal abbreviations
# like "art.", "R.", "n°", "L. 4121" or "24-13.599" where the period is not a
# sentence boundary. The semicolon is important for long modifying acts whose
# articles can otherwise form a single sentence spanning several pages.
_SENTENCE_END = re.compile(r"[a-zàâäéèêëîïôöùûüçœ]{2}[ ]*[.!?;][\s)»\"]")
# Only look for a boundary in the tail of the window, so chunks stay reasonably
# full instead of being cut very early on the first boundary found.
_BOUNDARY_ZONE = 0.6


def force_split_on_boundary(
    text: str,
    enc,
    max_tokens: int,
    overlap: int,
) -> list[str]:
    """Split oversized text into <= max_tokens chunks without cutting mid-word.

    Each cut is moved back to the nearest sentence end, else a line break, else
    a word boundary (space), searched in the last 40% of the token window.
    Consecutive chunks overlap by roughly ``overlap`` tokens so context is kept
    at the seam. No text is lost.
    """
    if not text.strip():
        return []
    if len(enc.encode(text)) <= max_tokens:
        return [text]

    overlap_chars = max(0, overlap) * 4
    chunks: list[str] = []
    remaining = text
    guard = 0
    while True:
        guard += 1
        if guard > 10000:  # pathological safety valve, should never trigger
            chunks.append(remaining.strip())
            break
        toks = enc.encode(remaining)
        if len(toks) <= max_tokens:
            tail = remaining.strip()
            if tail:
                chunks.append(tail)
            break
        window = enc.decode(toks[:max_tokens])
        cut = _boundary_cut(window)
        piece = window[:cut].strip()
        if piece:
            chunks.append(piece)
        # Re-include ~overlap chars (snapped to a word boundary) before the cut,
        # then everything after the decoded window. This never drops text.
        next_start = max(0, cut - overlap_chars)
        sp = window.find(" ", next_start)
        if sp != -1 and sp + 1 < cut:
            next_start = sp + 1
        new_remaining = window[next_start:] + remaining[len(window) :]
        # Guarantee forward progress.
        if len(new_remaining) >= len(remaining):
            next_start = cut
            new_remaining = window[next_start:] + remaining[len(window) :]
        remaining = new_remaining
    return chunks


def _boundary_cut(window: str) -> int:
    """Index in ``window`` to cut at: prefer a sentence end, then newline, then
    space, all in the tail zone; fall back to the last space anywhere."""
    zone_start = int(len(window) * _BOUNDARY_ZONE)
    best = -1
    for m in _SENTENCE_END.finditer(window):
        # Cut right after the punctuation (before the trailing whitespace).
        end = m.end() - 1
        if end >= zone_start:
            best = end
    if best != -1:
        return best
    nl = window.rfind("\n", zone_start)
    if nl != -1:
        return nl + 1
    sp = window.rfind(" ", zone_start)
    if sp != -1:
        return sp + 1
    sp = window.rfind(" ")
    if sp != -1:
        return sp + 1
    return len(window)


class LegalChunker:
    """Chunks legal text with article-aware splitting."""

    def __init__(
        self,
        chunk_size: int = CHUNK_SIZE,
        chunk_overlap: int = CHUNK_OVERLAP,
    ) -> None:
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self._enc = tiktoken.get_encoding("cl100k_base")

    # Max tokens for a section to be considered "title-only" and merged with next
    _TITLE_ONLY_MAX_TOKENS = 30

    def chunk(self, text: str) -> list[str]:
        if not text.strip():
            return []

        # Strategy 1: Try legal article splitting
        sections = ARTICLE_PATTERN.split(text)
        sections = [s.strip() for s in sections if s.strip()]

        if len(sections) > 1:
            sections = self._merge_title_only_sections(sections)
            return self._chunk_sections(sections)

        # Strategy 2: Try Markdown heading splitting
        md_sections = MARKDOWN_HEADING_PATTERN.split(text)
        md_sections = [s.strip() for s in md_sections if s.strip()]

        if len(md_sections) > 1:
            md_sections = self._merge_title_only_sections(md_sections)
            return self._chunk_sections(md_sections)

        # Strategy 3: Fallback — paragraph/sentence splitting
        return self._chunk_by_sentences(text)

    def _merge_title_only_sections(self, sections: list[str]) -> list[str]:
        """Merge title-only sections with the following section as a prefix."""
        if not sections:
            return sections

        merged: list[str] = []
        pending_prefix = ""

        for section in sections:
            if self._token_count(section) <= self._TITLE_ONLY_MAX_TOKENS:
                # This section is just a title — accumulate as prefix
                pending_prefix = (
                    f"{pending_prefix}\n{section}".strip() if pending_prefix else section
                )
            else:
                if pending_prefix:
                    section = f"{pending_prefix}\n\n{section}"
                    pending_prefix = ""
                merged.append(section)

        # If trailing titles remain, attach to last chunk or keep as-is
        if pending_prefix:
            if merged:
                merged[-1] = f"{merged[-1]}\n\n{pending_prefix}"
            else:
                merged.append(pending_prefix)

        return merged

    def _token_count(self, text: str) -> int:
        return len(self._enc.encode(text))

    def _chunk_sections(self, sections: list[str]) -> list[str]:
        chunks: list[str] = []
        for section in sections:
            if self._token_count(section) <= self.chunk_size:
                chunks.append(section)
            else:
                # Extract header (first line) to preserve in each sub-chunk
                lines = section.split("\n", 1)
                header = lines[0].strip()
                body = lines[1].strip() if len(lines) > 1 else ""

                if not body:
                    chunks.extend(self._force_split(section))
                else:
                    header_tokens = self._token_count(header + "\n\n")
                    sub_chunks = self._chunk_by_sentences(
                        body,
                        reserved_tokens=header_tokens,
                    )
                    for sub in sub_chunks:
                        chunks.append(f"{header}\n\n{sub}")
        return chunks

    def _chunk_by_sentences(self, text: str, reserved_tokens: int = 0) -> list[str]:
        effective_size = self.chunk_size - reserved_tokens

        # Split into paragraphs first
        paragraphs = re.split(r"\n\n+", text)
        sentences: list[str] = []
        for para in paragraphs:
            stripped = para.strip()
            if not stripped:
                continue
            # Tables are kept as a single "sentence" here — never split inside
            # a pipe row; oversized tables are cut between rows below.
            if contains_markdown_table(stripped):
                sentences.append(stripped)
                continue
            # Split sentences on period/exclamation/question followed by space or end
            parts = re.split(r"(?<=[.!?])\s+", stripped)
            sentences.extend(p for p in parts if p.strip())

        if not sentences:
            return [text] if text.strip() else []

        chunks: list[str] = []
        current_tokens: list[str] = []
        current_count = 0

        for sentence in sentences:
            s_count = self._token_count(sentence)

            # Markdown tables are never cut at an arbitrary token boundary:
            # a table within budget stays whole in its own chunk, a larger one
            # is cut between rows with its header repeated on every piece.
            if contains_markdown_table(sentence):
                if current_tokens:
                    chunks.append(" ".join(current_tokens))
                    current_tokens = []
                    current_count = 0
                chunks.extend(
                    split_markdown_table_block(
                        sentence, self._enc, effective_size, TABLE_ROW_MAX_TOKENS
                    )
                )
                continue

            if s_count > effective_size:
                # Flush current buffer
                if current_tokens:
                    chunks.append(" ".join(current_tokens))
                    current_tokens = []
                    current_count = 0
                # Force-split oversized sentence by tokens
                chunks.extend(self._force_split(sentence))
                continue

            if current_count + s_count > effective_size:
                chunks.append(" ".join(current_tokens))
                # Overlap: keep last sentences up to overlap token count
                overlap_tokens: list[str] = []
                overlap_count = 0
                for s in reversed(current_tokens):
                    sc = self._token_count(s)
                    if overlap_count + sc > self.chunk_overlap:
                        break
                    overlap_tokens.insert(0, s)
                    overlap_count += sc
                current_tokens = overlap_tokens
                current_count = overlap_count

            current_tokens.append(sentence)
            current_count += s_count

        if current_tokens:
            chunks.append(" ".join(current_tokens))

        return chunks

    def _force_split(self, text: str) -> list[str]:
        return force_split_on_boundary(text, self._enc, self.chunk_size, self.chunk_overlap)
