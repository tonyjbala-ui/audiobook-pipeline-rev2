"""Stage 3, structure: find chapter boundaries from the text layer. Audible style file list is made by the script stage."""
import difflib
import logging
import re
from collections import Counter

from worker.prep import pageparts
from worker.prep.textutils import has_spaced_letters, label_from_heading_line, title_case as _title_case
# Backmatter exclusion keywords are defined once in page_types.py next to
# the label table (issue #42); this is the "narration stops here" table.
from worker.prep.page_types import BACKMATTER_EXCLUSION_RE as BACK_MATTER_RE

logger = logging.getLogger(__name__)

# Chapter boundary cascade (#39):
#   Tier 1 — PDF outline/bookmarks (doc.get_toc), mapped to logical pages.
#   Tier 2 — printed TOC entries aligned by a folio-to-PDF-page offset.
#   Tier 3 — in-body headings (CHAPTER/roman/unnumbered) plus layout geometry.
#   Escape hatch — one targeted LLM call when 3+ TOC entries stay unresolved.
MIN_TOC_ENTRIES = 3
TOC_OFFSET_DRIFT = 2

# Printed TOC rows that are navigation/backmatter, never narrated chapters.
_NON_CHAPTER_TOC_RE = re.compile(
    r"^(?:"
    r"(?:table\s+of\s+)?contents"
    r"|(?:list|table)\s+of\s+(?:illustrations?|figures?|maps?|plates?|tables?|abbreviations?|charts?)"
    r"|illustrations?|plates?"
    r"|(?:general|subject|name|author|title|alphabetical)?\s*index(?:\s+of\s+.*)?"
    r"|bibliography|references|works\s+cited|further\s+reading"
    r"|glossary"
    r"|acknowledge?ments?|acknowledgements?"
    r"|about\s+the\s+author"
    r"|publisher'?s?\s+(?:note|announcements?|ads?)"
    r"|advertisements?|colophon"
    r"|(?:also\s+by|other\s+books\s+by)\b.*"
    r"|cover|title\s+page|half[- ]title|copyright(\s+page)?|front\s+matter"
    r")\s*[.:]?$",
    re.IGNORECASE,
)


WORDS = "ONE TWO THREE FOUR FIVE SIX SEVEN EIGHT NINE TEN ELEVEN TWELVE THIRTEEN FOURTEEN FIFTEEN SIXTEEN SEVENTEEN EIGHTEEN NINETEEN TWENTY".split()
ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
HEADING_RE = re.compile(r"^\s*([A-Z]{6,9}|CHAPTER)\b[\s.:]*(.*?)[\s.,:;]*$")
# 'Chapter IV' / 'Chapter 4' / 'Chapter Four' set in mixed case (typeset books with a real text layer). Stricter than the
# upper-case form: the word must be exactly 'Chapter' and the rest of the line exactly one numeral, so no guessing.
MIXED_HEADING_RE = re.compile(r"^\s*Chapter\s+([IVXLC]+|\d{1,3}|[A-Z][a-z]+)\s*[.:]?\s*$")
# Single-line numbered chapter with inline title (common in EPUB/DOCX):
# 'Chapter 1: The Arrival', 'Chapter Two — Departure', 'CHAPTER 3 - Return'.
INLINE_CHAPTER_RE = re.compile(
    r"^\s*(?:Chapter|CHAPTER)\s+([IVXLC]+|\d{1,3}|[A-Z][a-z]+|[A-Z]+)\s*(?::|\u2014|\u2013|\s-\s)\s*(.+?)\s*$"
)
# Lessons instead of chapters (Ramacharaka/Atkinson course books, YOGeBooks editions): 'The First Lesson.' alone on its line,
# then the lesson title. Also 'Lesson IV' / 'LESSON 4' / 'LESSON NUMBER 4'. The line must be only the heading: a contents line
# ('The First Lesson.......The Coming of the Master.') or a sentence ('Thus endeth our First Lesson.') is never one.
ORDINALS = ("FIRST SECOND THIRD FOURTH FIFTH SIXTH SEVENTH EIGHTH NINTH TENTH ELEVENTH TWELFTH THIRTEENTH FOURTEENTH FIFTEENTH "
            "SIXTEENTH SEVENTEENTH EIGHTEENTH NINETEENTH TWENTIETH").split()
ORDINAL_LESSON_RE = re.compile(r"^\s*(The|THE)\s+([A-Z][a-z]+|[A-Z]+)\s+(Lesson|LESSON)\s*[.:]?\s*$")
NUMBERED_LESSON_RE = re.compile(r"^\s*(Lesson|LESSON)\s+(?:(?:Number|NUMBER|No\.?|NO\.?)\s*)?([IVXLC]+|\d{1,3}|[A-Z][a-z]+|[A-Z]+)\s*[.:]?\s*$")
# A contents line for a lesson: the heading, dot leaders, then the title.
TOC_LESSON_RE = re.compile(r"^\s*(.*?\b(?:Lesson|LESSON)\b(?:\s+\S+)?\.?)\s*(?:[.\u2026]\s*){3,}(\S.*?)\s*$")

# Unnumbered section headings: Introduction, Preface, Part I, Prologue, Epilogue, etc.
# These are standalone lines (not merged with body text) that mark section boundaries.
UNNUMBERED_SECTION_RE = re.compile(
    r"^\s*(Introduction|Introductory Note|Note to the Reader|Preface|Author's Note|Author's Foreword|"
    r"Foreword|Prologue|Epilogue|Afterword|Coda|"
    r"Part\s+[IVXLC]+|Part\s+\d+|Part\s+[A-Z][a-z]*|"
    r"Book\s+(?:(?=[IVXLCivxlc])[Cc]{0,3}(?:[Xx][Cc]|[Xx][Ll]|[Ll]?[Xx]{0,3})(?:[Ii][Xx]|[Ii][Vv]|[Vv]?[Ii]{0,3})|\d+|One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten|Eleven|Twelve|Thirteen|Fourteen|Fifteen|Sixteen|Seventeen|Eighteen|Nineteen|Twenty)|"
    r"Appendix\s+[A-Z0-9]+|Appendix\s+[A-Z][a-z]*|"
    r"Interlude|Intermezzo|Prelude|Overture|Curtain|Raise|Drop|"
    r"Act\s+[IVXLC]+|Act\s+\d+|Act\s+[A-Z][a-z]*|"
    r"Scene\s+[IVXLC]+|Scene\s+\d+|Scene\s+[A-Z][a-z]*)\s*[.:]?\s*$",
    re.IGNORECASE,
)


def chapter_number(token):
    if token.isdigit():
        return int(token)
    if token in WORDS:
        return WORDS.index(token) + 1
    if set(token) <= set(ROMAN):
        total = 0
        for a, b in zip(token, token[1:] + " "):
            total += -ROMAN[a] if b in ROMAN and ROMAN[b] > ROMAN[a] else ROMAN[a]
        return total
    return None


def is_chapter_word(word):
    """CHAPTER, or what OCR makes of it (CUAPTER, CIEAPTER, OUAPTER): upper-case letters, 6 to 9 of them, 70% like CHAPTER."""
    return word == "CHAPTER" or (re.fullmatch(r"[A-Z]{6,9}", word) is not None and difflib.SequenceMatcher(None, word, "CHAPTER").ratio() >= 0.7
                                 and word not in ("CHAPTERS", "CAPTAIN", "CHARTER", "CHAPLET"))


def lesson_number(line):
    """Number of a lesson heading line ('The First Lesson.', 'LESSON IV', 'Lesson 12'), else None."""
    m = ORDINAL_LESSON_RE.match(line)
    if m:
        word = m.group(2)
        if (m.group(1).isupper() != word.isupper()) or (m.group(1).isupper() != m.group(3).isupper()):
            return None                                   # 'The FIRST lesson': one case for the whole line
        return ORDINALS.index(word.upper()) + 1 if word.upper() in ORDINALS else None
    m = NUMBERED_LESSON_RE.match(line)
    if m:
        tok = m.group(2)
        if tok[1:].islower() and tok.upper() not in WORDS:    # 'Lesson Summary': not a numeral
            return None
        return chapter_number(tok.upper()) or None
    return None


def _inline_chapter_heading(line):
    """(number, title_text) for a single-line 'Chapter N: Title' heading, else None."""
    m = INLINE_CHAPTER_RE.match(line)
    if not m:
        return None
    tok = m.group(1)
    if tok[1:].islower() and tok.upper() not in WORDS:
        return None
    n = chapter_number(tok.upper())
    if n is None:
        return None
    title_text = m.group(2).strip()
    if not title_text or len(title_text) > 80:
        return None
    if re.search(r"\.{3,}|\u2026", title_text):
        return None
    return n, title_text


def heading_number(line, expected):
    """(number, guessed) for a 'CHAPTER <number>' line, else None. The number may be a roman numeral, digits or a word.
    OCR often damages the numeral ('I I r', 'X V', 'X f I'): a short unreadable token after an upper-case CHAPTER is
    taken to be the next chapter in sequence (guessed=True, and a warning is written by run()).
    A lesson heading (see lesson_number) counts the same way as a chapter heading."""
    n = lesson_number(line)
    if n:
        return n, False
    m = MIXED_HEADING_RE.match(line)
    if m:
        tok = m.group(1)
        if tok[1:].islower() and tok.upper() not in WORDS:      # 'Chapter Summary', 'Chapter Ill': not a numeral
            return None
        n = chapter_number(tok.upper())
        return (n, False) if n else None
    m = HEADING_RE.match(line)
    if not m:
        return None
    if not is_chapter_word(m.group(1)):
        return None
    rest = m.group(2).strip()
    if re.fullmatch(r"[A-Z]+|\d+", rest):
        n = chapter_number(rest)
        if n is not None:
            return n, False
    collapsed = re.sub(r"\s+", "", rest)
    if 0 < len(rest) <= 8 and re.fullmatch(r"[A-Za-z0-9|!.,]+", collapsed):
        n = chapter_number(collapsed.upper().strip(".,"))
        if n is not None and not (" " in rest and n != expected):     # 'I I' is more likely III than II when III is next
            return n, False
        return expected, True
    return None


def body_start(lines, title, running=()):
    """Index of the first line of a unit that is not blank and not part of its running header (or len(lines))."""
    z = pageparts.header_zone(lines, title, running)
    i = z[1] if z else 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    return i


def back_matter_unit(units, after_unit, title, running=()):
    """First unit after `after_unit` whose first line below the running header is a back-matter heading
    (Bibliography, Index, Publishers' Announcement, ...): (unit index, heading text), or None."""
    for ui in range(after_unit + 1, len(units)):
        lines = units[ui]["text"].split("\n")
        i = body_start(lines, title, running)
        if i < len(lines) and BACK_MATTER_RE.match(lines[i]):
            return ui, lines[i].strip()
    return None


def heading_title(lines):
    """An upper-case title is put in title case; a title set in mixed case is kept as printed.

    OCR spaced-letter debris ('H E N W E') is not part of a title: dropping
    those lines keeps the readable words and avoids shipping garbage into
    the TOC and spoken header (issue #218 reopened).
    """
    lines = [line for line in lines if not has_spaced_letters(line)]
    text = re.sub(r"\s+", " ", " ".join(lines)).strip()
    if not text:
        return ""
    return _title_case(text) if pageparts._mostly_upper(text) else text


_BOOK_PHRASE_RE = re.compile(r"^\s*Book\s+[A-Za-z]+\s*[.:]?\s*$", re.IGNORECASE)


def _book_phrase_heading(lines, li, expected):
    """A 'Book <word>' line that is not a numbered division ('BOOK CAME') starts no
    section by itself, but when it is the middle line of a longer all-caps heading
    ('HOW THIS' / 'BOOK CAME' / 'TO BE') that heading is still detected, labelled
    by its own first line rather than by the 'Book ...' fragment (issue #218)."""
    if not _BOOK_PHRASE_RE.match(lines[li]) or li == 0:
        return None
    prev = lines[li - 1].strip()
    if not (prev and len(prev) <= 50 and pageparts._mostly_upper(prev)) or unnumbered_section_number(prev, expected):
        return None
    label = re.sub(r"\s+", " ", prev).strip(" .:")
    return expected, (_title_case(label) if pageparts._mostly_upper(label) else label)


def unnumbered_section_number(line, expected):
    """(number, label) for an unnumbered section heading line, else None.
    Returns a sequential number and the section label (e.g., 'Introduction', 'Part I')."""
    m = UNNUMBERED_SECTION_RE.match(line)
    if not m:
        return None
    label = re.sub(r"\s+", " ", m.group(1)).strip()
    # Title-case the label for display, but preserve Roman numerals
    if pageparts._mostly_upper(label):
        # Preserve Roman numerals after Part/Book/Act/Scene/Appendix
        mm = re.match(r"^(Part|Book|Act|Scene|Appendix)\s+([IVXLC]+)$", label, re.IGNORECASE)
        if mm:
            label = f"{mm.group(1).title()} {mm.group(2)}"
        else:
            label = _title_case(label)
    return expected, label


# Standalone Roman numeral line (including non-standard additive forms like XXXX for 40).
BARE_ROMAN_RE = re.compile(r"^\s*([IVXLC]{1,7})\s*\.?\s*$")
# Standalone Roman numeral line allowing common Tesseract I-confusables (], |, l, 1).
_OCR_ROMAN_RE = re.compile(r"^\s*([IVXLC\]|l1]{1,7})\s*\.?\s*$")
_OCR_ROMAN_TRANS = str.maketrans({"]": "I", "|": "I", "l": "I", "1": "I"})
# Printed TOC entry with dot/dash leaders, optional short OCR leader-noise tokens
# (e.g. "....... eee 1", "...................064 2"), and an optional page number.
TOC_ENTRY_RE = re.compile(
    r"^\s*(?:([IVXLC]{1,7})[.\s]+)?([A-Za-z][^.\n]{3,80}?)\s*"
    r"(?:[.\u2026_\-]\s*){3,}"
    r"(?:(?:[A-Za-z0-9.,:;~*'_\-\u2026]{1,8}\s+){0,2}?(\d{1,4}|[ivxlc]{1,6}))?\s*$"
)


def _parse_ocr_roman(line: str) -> int | None:
    """Parse a standalone Roman numeral line, tolerating common Tesseract I-confusables.

    Tesseract frequently misreads 'II' as 'I]', 'I|', or 'Il', and 'III' as 'II]' or 'II|'.
    Requires at least one real Roman letter [IVXLC] so pure page numbers like '1', '2', '3'
    never match.
    """
    m = _OCR_ROMAN_RE.match(line)
    if not m:
        return None
    tok = m.group(1)
    if not any(c in ROMAN for c in tok):
        return None
    normalized = tok.translate(_OCR_ROMAN_TRANS)
    return chapter_number(normalized)


def _is_non_chapter_toc_title(title: str) -> bool:
    """True for navigation/backmatter rows that are never narrated chapters (issue #39)."""
    norm = re.sub(r"\s+", " ", (title or "").strip(" .,:;~-*'\"")).strip()
    if not norm:
        return True
    if _NON_CHAPTER_TOC_RE.match(norm):
        return True
    # 'List of Illustrations' / 'Index' can arrive with OCR noise appended.
    first = norm.split()[0].casefold() if norm.split() else ""
    return first in {"contents"} and len(norm.split()) <= 3


def _page_number_only(line: str) -> int | None:
    s = (line or "").strip()
    if re.fullmatch(r"\d{1,4}", s):
        n = int(s)
        return n if 1 <= n <= 1500 else None
    return None


def _looks_like_columnar_toc_title(line: str) -> bool:
    s = (line or "").strip()
    if len(s) < 3 or len(s) > 85:
        return False
    if re.search(r"\.{3,}|\u2026{2,}", s):
        return False
    if _page_number_only(s) is not None:
        return False
    if _is_non_chapter_toc_title(s):
        return False
    words = re.findall(r"[A-Za-z]+", s)
    if not words or len(words) > 12:
        return False
    letters = [c for c in s if c.isalpha()]
    if not letters:
        return False
    if s[-1] in ".!?" and len(words) > 5 and any(c.islower() for c in s[1:]):
        return False
    return True


def _parse_columnar_toc_lines(toc_pages: list[dict]) -> list[dict]:
    """Parse printed TOCs that use columns instead of dot leaders (Unfinished Victory).

    Accepts both 'CHAPTER 4' / 'FAMINE OVER EUROPE' / '28' triples and
    'Introduction' / '5' pairs, preserving the title text and printed page.
    """
    lines: list[str] = []
    for p in toc_pages:
        lines.extend(str(p.get("text") or "").split("\n"))
    heading_line_re = re.compile(
        r"^\s*(?:CHAPTER|Chapter|PART|Part|BOOK|Book|ACT|Act|SECTION|Section)\s+"
        r"([IVXLC]+|\d{1,3}|[A-Z][a-z]+)\s*[.:]?\s*$"
    )
    entries: list[dict] = []
    seen: set[str] = set()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s or re.fullmatch(r"(?:table\s+of\s+)?contents", s, re.IGNORECASE):
            i += 1
            continue
        # Triple: heading line, title line, lone printed page number.
        if heading_line_re.match(s) and i + 2 < len(lines):
            title_line = lines[i + 1].strip()
            page_num = _page_number_only(lines[i + 2])
            if page_num is not None and _looks_like_columnar_toc_title(title_line):
                raw_title = re.sub(r"\s+", " ", title_line).strip(" .,:;~-*'\"")
                key = re.sub(r"[^a-z0-9]", "", raw_title.lower())
                if len(re.sub(r"[^A-Za-z]", "", raw_title)) >= 4 and key not in seen:
                    seen.add(key)
                    title = _title_case(raw_title) if pageparts._mostly_upper(raw_title) else raw_title
                    entries.append({"title": title, "page": page_num})
                i += 3
                continue
        # Pair: title line followed by a lone printed page number.
        if i + 1 < len(lines):
            page_num = _page_number_only(lines[i + 1])
            if page_num is not None and _looks_like_columnar_toc_title(s):
                raw_title = re.sub(r"\s+", " ", s).strip(" .,:;~-*'\"")
                # Strip a leading bare roman numeral if present ('II The Divided Light').
                raw_title = re.sub(r"^(?:[IVXLC]{1,7})[.\s]+", "", raw_title).strip()
                key = re.sub(r"[^a-z0-9]", "", raw_title.lower())
                if len(re.sub(r"[^A-Za-z]", "", raw_title)) >= 4 and key not in seen:
                    seen.add(key)
                    title = _title_case(raw_title) if pageparts._mostly_upper(raw_title) else raw_title
                    entries.append({"title": title, "page": page_num})
                i += 2
                continue
        i += 1
    return entries


def parse_toc_entries(toc_pages: list[dict]) -> list[dict]:
    """Extract chapter/section titles from printed table-of-contents pages (#39).

    Returns a list of ``{"title": str, "page": int | None}`` entries in order,
    ignoring very short or noise-heavy OCR fragments and non-chapter rows
    (List of Illustrations, Index, Bibliography, Glossary, ...).
    """
    entries: list[dict] = []
    seen: set[str] = set()
    for p in toc_pages:
        lines = (p.get("text") or "").split("\n")
        for idx, ln in enumerate(lines):
            m = TOC_ENTRY_RE.match(ln)
            if not m:
                continue
            raw_title = re.sub(r"\s+", " ", m.group(2)).strip(" .,:;~-*'\"")
            # Check if previous line was a wrapped title continuation (no dots, no digits).
            if idx > 0 and len(raw_title) < 40:
                prev = lines[idx - 1].strip()
                if (
                    prev
                    and _parse_ocr_roman(prev) is None
                    and not TOC_ENTRY_RE.match(prev)
                    and not re.search(r"\.{3,}|\d", prev)
                    and 4 <= len(prev) <= 55
                    and prev[0].isupper()
                    and prev.lower() not in ("contents", "table of contents", "page", "pages")
                ):
                    raw_title = f"{prev} {raw_title}"
            alpha = re.sub(r"[^A-Za-z]", "", raw_title)
            if len(alpha) < 6:
                continue
            if raw_title.lower() in ("contents", "table of contents"):
                continue
            if _is_non_chapter_toc_title(raw_title):
                continue
            key = alpha.lower()
            if key in seen:
                continue
            seen.add(key)
            page_tok = m.group(3)
            page_num = int(page_tok) if (page_tok and page_tok.isdigit()) else None
            title = _title_case(raw_title) if pageparts._mostly_upper(raw_title) else raw_title
            entries.append({"title": title, "page": page_num})
    if not entries:
        columnar = _parse_columnar_toc_lines(toc_pages)
        entries.extend(columnar)
    return entries


def _is_caps_heading_line(line: str) -> bool:
    """True for a standalone ALL-CAPS chapter title line (not a Roman numeral or prose)."""
    s = line.strip()
    if not s or len(s) > 65:
        return False
    if _parse_ocr_roman(s) is not None:
        return False
    if has_spaced_letters(s):
        return False
    letters = [c for c in s if c.isalpha()]
    if len(letters) < 4:
        return False
    upper_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
    return upper_ratio >= 0.72


def _is_title_heading_line(line: str) -> bool:
    """True for a short standalone Title-Case chapter title line (not a Roman numeral or prose)."""
    s = line.strip()
    if len(s) < 4 or len(s) > 65:
        return False
    if _parse_ocr_roman(s) is not None:
        return False
    if has_spaced_letters(s):
        return False
    if s[-1] in ".!?":
        return False
    if len(s.split()) > 8:
        return False
    words = re.findall(r"[A-Za-z]+", s)
    if not words:
        return False
    if not words[0][0].isupper():
        return False
    long_words = [w for w in words if len(w) > 3]
    if long_words:
        return sum(1 for w in long_words if w[0].isupper()) / len(long_words) >= 0.75
    cap_words = sum(1 for w in words if w[0].isupper())
    return cap_words >= 1 and (cap_words / len(words)) >= 0.5


def find_roman_headings(units: list[dict]) -> list[dict]:
    """Detect chapters headed by a bare Roman numeral followed by an ALL-CAPS or Title-Case title.

    Handles books that omit the word 'CHAPTER' (e.g. 'VI\\nTHE DUALITY OF ELECTRIC EFFECT'
    or 'I]\\nCrossing the Ford') and chapters that begin mid-page. Requires at least 2 headings
    across the book so a single stray Roman numeral never triggers false splitting.
    """
    found: list[dict] = []
    for ui, u in enumerate(units):
        lines = u["text"].split("\n")
        li = 0
        while li < len(lines):
            n = _parse_ocr_roman(lines[li])
            if not n or n > 100:
                li += 1
                continue
            k = li + 1
            while k < len(lines) and not lines[k].strip():
                k += 1
            if k >= len(lines):
                li += 1
                continue
            if _is_caps_heading_line(lines[k]):
                title_lines = []
                while k < len(lines) and len(title_lines) < 3 and _is_caps_heading_line(lines[k]):
                    title_lines.append(lines[k].strip().lstrip("‘'\""))
                    k += 1
            elif _is_title_heading_line(lines[k]):
                title_lines = [lines[k].strip().lstrip("‘'\"")]
                k += 1
                while k < len(lines) and len(title_lines) < 3 and _is_caps_heading_line(lines[k]):
                    title_lines.append(lines[k].strip().lstrip("‘'\""))
                    k += 1
            else:
                li += 1
                continue
            title = heading_title(title_lines)
            if not title or len(re.sub(r"[^A-Za-z]", "", title)) < 4:
                li = k
                continue
            # If OCR dropped an 'I' from a Roman numeral (e.g. XXXIII read as XXXII),
            # keep both chapters by advancing the number when the title is distinct.
            if found and n <= found[-1]["number"]:
                if pageparts.similar(title, found[-1]["title"]) >= 0.8:
                    li = k
                    continue
                n = found[-1]["number"] + 1
            found.append({
                "unit": ui,
                "line": li,
                "title_end": k,
                "number": n,
                "title": title,
            })
            li = k
    return found if len(found) >= 2 else []


def _norm_title(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", (text or "").lower()).strip()


def _title_similarity(candidate: str, target: str) -> float:
    """Fuzzy line-to-TOC-title similarity with a prefix bonus for OCR truncation."""
    a = _norm_title(candidate)
    b = _norm_title(target)
    if len(a) < 4 or len(b) < 4:
        return 0.0
    if a == b:
        return 1.0
    score = difflib.SequenceMatcher(None, a, b).ratio()
    if a.startswith(b) or b.startswith(a):
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        if len(shorter) >= max(6, len(longer) - 4):
            score = max(score, 0.9)
    return score


def _match_toc_entry(
    candidate: str,
    toc_entries: list[dict],
    min_ratio: float = 0.78,
    exclude: set[int] | None = None,
) -> tuple[int, dict] | None:
    cand_norm = _norm_title(candidate)
    if len(cand_norm) < 6:
        return None
    best: tuple[int, dict] | None = None
    best_score = min_ratio
    for idx, entry in enumerate(toc_entries):
        if exclude and idx in exclude:
            continue
        title = entry.get("title", "")
        if not title:
            continue
        score = _title_similarity(cand_norm, title)
        if score >= best_score:
            best_score = score
            best = (idx, entry)
    return best


def _match_toc_title(candidate: str, toc_entries: list[dict], min_ratio: float = 0.78) -> str | None:
    """Return the best-matching TOC title for a candidate heading line, else None."""
    found = _match_toc_entry(candidate, toc_entries, min_ratio=min_ratio)
    return found[1]["title"] if found else None


_GENERIC_CHAPTER_TITLE_RE = re.compile(
    r"^\s*(?:chapter|lesson|part|book|act|scene|section)\s+"
    r"(?:[IVXLC]+|\d{1,3}|[A-Za-z]+)\s*[.:]?\s*$",
    re.IGNORECASE,
)


def _is_generic_chapter_title(title: str) -> bool:
    return bool(_GENERIC_CHAPTER_TITLE_RE.match(title or ""))


_UNNUMBERED_SECTION_LABEL_RE = re.compile(
    r"^\s*(?:introduction|preface|foreword|prologue|epilogue|afterword|part\s+[IVXLC0-9A-Za-z]+|"
    r"book\s+[IVXLC0-9A-Za-z]+|appendix\s+[A-Z0-9]+)\s*[.:]?\s*$",
    re.IGNORECASE,
)


def _should_prefer_toc_title(head_title: str, toc_title: str) -> bool:
    """The printed TOC is cleaner than OCR-damaged body text; keep a real body
    title when the TOC row is only a generic 'Chapter N' or bare section label."""
    if not toc_title:
        return False
    if not head_title:
        return True
    if _norm_title(toc_title) == _norm_title(head_title):
        return False
    if _is_generic_chapter_title(toc_title) or _UNNUMBERED_SECTION_LABEL_RE.match(toc_title):
        if not _is_generic_chapter_title(head_title) and not _UNNUMBERED_SECTION_LABEL_RE.match(head_title):
            return False
    return True


def _unit_printed_folio(unit: dict) -> int | None:
    """Printed Arabic page number in the unit's running header or footer."""
    text = unit.get("text") or ""
    lines = text.split("\n")
    first = next((ln.strip() for ln in lines if ln.strip()), "")
    # 'CHAPTER 1' / 'LESSON 4' is a heading, not a header page number.
    chapter_heading = bool(
        re.match(r"^\s*(?:chapter|lesson|part|book|act|scene|section)\b", first, re.IGNORECASE)
        or _parse_ocr_roman(first) is not None
    )
    if first and not chapter_heading:
        try:
            zone = pageparts.header_zone(lines, "", ())
        except Exception:
            zone = None
        if zone and isinstance(zone[2], int) and 1 <= zone[2] <= 1500:
            return zone[2]
    footer = pageparts.footer_number(lines)
    if footer:
        num = footer[1]
        if 1 <= num <= 1500:
            return num
    return None


def _consensus_delta(deltas: list[int], tolerance: int = TOC_OFFSET_DRIFT) -> tuple[int | None, bool]:
    """Return (consensus_offset, reliable) from candidate pdf-minus-printed deltas.

    A delta is reliable when a single value explains the consensus within the
    ±1–2 page drift tolerance (blank leaves / unnumbered plates). One anchor is
    accepted; two disagreeing anchors are not.
    """
    if not deltas:
        return None, False
    scored = []
    for candidate in set(deltas):
        inliers = [d for d in deltas if abs(d - candidate) <= tolerance]
        scored.append((len(inliers), candidate, inliers))
    best_count, best_candidate, best_inliers = max(scored, key=lambda x: (x[0], -abs(x[1])))
    if len(deltas) == 1:
        return deltas[0], True
    threshold = max(2, (len(deltas) + 1) // 2)
    if best_count < threshold:
        return None, False
    counts = Counter(best_inliers)
    top_delta, top_count = counts.most_common(1)[0]
    if top_count >= 2:
        return top_delta, True
    ordered = sorted(best_inliers)
    return ordered[len(ordered) // 2], True


def _unit_index_by_pdf_page(units: list[dict]) -> dict[int, int]:
    return {u.get("pdf_page"): i for i, u in enumerate(units) if isinstance(u.get("pdf_page"), int)}


def _find_title_line_in_unit(unit: dict, title: str, min_ratio: float = 0.72, max_lines: int = 20) -> tuple[int, int, float] | None:
    lines = (unit.get("text") or "").split("\n")
    nonempty = [i for i, ln in enumerate(lines) if ln.strip()][:max_lines]
    first_blank = False
    best: tuple[int, int, float] | None = None
    for pos, idx in enumerate(nonempty):
        line = lines[idx].strip()
        if len(line) < 3 or len(line) > 100:
            continue
        score = _title_similarity(line, title)
        end = idx + 1
        if pos + 1 < len(nonempty):
            nxt_idx = nonempty[pos + 1]
            nxt = lines[nxt_idx].strip()
            if nxt and len(nxt) <= 70:
                joined_score = _title_similarity(f"{line} {nxt}", title)
                if joined_score > score + 0.05:
                    score = joined_score
                    end = nxt_idx + 1
        if score >= min_ratio and (best is None or score > best[2]):
            best = (idx, end, score)
            if score >= 0.98:
                break
    return best


def _heading_block_end(lines: list[str], li: int) -> int:
    """End line (exclusive) of a heading block beginning at li."""
    s = lines[li].strip()
    if not s:
        return li
    if heading_number(s, 1) is not None and len(s) > 14:
        return li + 1          # inline 'CHAPTER 1: Title' already complete
    k = li + 1
    while k < len(lines) and not lines[k].strip():
        k += 1
    added = 0
    while k < len(lines) and lines[k].strip() and added < 3:
        t = lines[k].strip()
        if len(t) > 65 or t[0] in "\u201c\u201d\u2018\u2019\"'":
            break
        if not (pageparts._mostly_upper(t) or _is_title_heading_line(t)):
            break
        if len(t) > 10 and any(c in t for c in ".!?") and not pageparts._mostly_upper(t):
            break
        k += 1
        added += 1
    return k


def _find_section_break_in_unit(unit: dict, expected: int = 1, max_lines: int = 20) -> tuple[int, int] | None:
    lines = (unit.get("text") or "").split("\n")
    nonempty = [i for i, ln in enumerate(lines) if ln.strip()][:max_lines]
    for idx in nonempty:
        line = lines[idx].strip()
        if heading_number(line, expected) is not None or unnumbered_section_number(line, expected) is not None:
            return idx, _heading_block_end(lines, idx)
        if is_chapter_word(line):
            return idx, _heading_block_end(lines, idx)
        if _parse_ocr_roman(line) is not None:
            # Bare Roman numeral followed by a title-ish line.
            later = [j for j in nonempty if j > idx]
            if later:
                nxt = lines[later[0]].strip()
                if _is_caps_heading_line(nxt) or _is_title_heading_line(nxt):
                    return idx, _heading_block_end(lines, idx)
    return None


def _reuse_or_add_head(
    heads: list[dict],
    ui: int,
    line: int,
    title_end: int,
    title: str,
    *,
    source: str = "from_toc",
    number: int | None = None,
) -> dict:
    """Reuse an existing head on the same unit (updating its cleaner TOC title),
    otherwise append a new head."""
    existing = None
    for h in heads:
        if h.get("unit") != ui:
            continue
        hline = h.get("line", 0)
        if line < 0 or hline < 0 or abs(hline - line) <= 4 or hline <= line:
            existing = h
            break
    if existing is not None:
        if _should_prefer_toc_title(existing.get("title", ""), title):
            existing["title"] = title
        existing[source] = True
        return existing
    n = number if number is not None else len(heads) + 1
    head = {
        "unit": ui,
        "line": line,
        "title_end": title_end,
        "number": n,
        "title": title,
        source: True,
    }
    unum = unnumbered_section_number(title, n)
    if unum:
        head["unnumbered"] = True
        head["label"] = unum[1]
    heads.append(head)
    return head


def _locate_toc_entry_aligned(
    units: list[dict],
    entry: dict,
    delta: int,
    min_page: int,
    avoid_units: set[int] | None = None,
) -> tuple[int, int, int] | None:
    """Find (unit_index, line, title_end) for a TOC entry at printed_page + delta.

    Searches a ±2-page window for the fuzzy title, then a section break, then
    falls back to the top of the mapped target page when the target is in the
    extracted range and the heading is unreadable.
    """
    printed = entry.get("page")
    if not isinstance(printed, int):
        return None
    target = printed + delta
    page_to_ui = _unit_index_by_pdf_page(units)
    avoid = avoid_units or set()
    pages = sorted(
        p for p, ui in page_to_ui.items()
        if ui not in avoid and p >= min_page and abs(p - target) <= TOC_OFFSET_DRIFT
    )
    pages.sort(key=lambda p: (abs(p - target), p))
    if not pages:
        return None
    # 1. Fuzzy title in the alignment window.
    for p in pages:
        ui = page_to_ui[p]
        hit = _find_title_line_in_unit(units[ui], entry["title"], min_ratio=0.68)
        if hit:
            line, end, _score = hit
            return ui, line, end
    # 2. Section break in the alignment window.
    for p in pages:
        ui = page_to_ui[p]
        brk = _find_section_break_in_unit(units[ui])
        if brk:
            return ui, brk[0], brk[1]
    # 3. Top of the aligned page, only when the exact mapped target exists in
    # the extracted range and is not already claimed (issue #329). Falling
    # back to the nearest boundary page fabricates phantom chapters for TOC
    # entries that lie outside a partial page range.
    if target not in pages:
        return None
    ui = page_to_ui[target]
    lines = (units[ui].get("text") or "").split("\n")
    first_line = next((i for i, ln in enumerate(lines) if ln.strip()), 0)
    return ui, first_line, first_line


def _find_outline_headings(units: list[dict], outline: list[dict] | None) -> list[dict]:
    """Tier 1: map a real PDF outline (3+ entries on distinct logical pages) to units."""
    if not outline:
        return []
    entries = []
    for item in outline:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        page = item.get("page")
        if not title or not isinstance(page, int) or page < 1:
            continue
        if _is_non_chapter_toc_title(title):
            continue
        entries.append({"title": title, "page": page, "level": item.get("level", 1)})
    if not entries:
        return []
    distinct_pages = {e["page"] for e in entries}
    if len(entries) < MIN_TOC_ENTRIES or len(distinct_pages) < MIN_TOC_ENTRIES:
        return []
    page_to_ui = _unit_index_by_pdf_page(units)
    heads: list[dict] = []
    for entry in entries:
        ui = page_to_ui.get(entry["page"])
        if ui is None:
            continue
        unit = units[ui]
        text = (unit.get("text") or "").strip()
        if len(text) < 10:
            continue                    # validate outline target against body text
        hit = _find_title_line_in_unit(unit, entry["title"], min_ratio=0.5, max_lines=25)
        if hit:
            line, end = hit[0], hit[1]
        else:
            brk = _find_section_break_in_unit(unit, expected=len(heads) + 1)
            if brk:
                line, end = brk
            else:
                line = next((i for i, ln in enumerate(text.split("\n")) if ln.strip()), 0)
                end = line
        n = len(heads) + 1
        title = entry["title"]
        head = {
            "unit": ui,
            "line": line,
            "title_end": end,
            "number": n,
            "title": title,
            "from_outline": True,
        }
        unum = unnumbered_section_number(title, n)
        if unum:
            head["unnumbered"] = True
            head["label"] = unum[1]
        heads.append(head)
    if len(heads) < MIN_TOC_ENTRIES or len({u["unit"] for u in heads}) < MIN_TOC_ENTRIES:
        return []
    return heads


def _llm_align_toc(
    toc_entries: list[dict],
    units: list[dict],
    existing_heads: list[dict],
    unresolved: list[dict],
    llm_client,
) -> list[dict]:
    """One targeted LLM call for a printed TOC that deterministic alignment cannot resolve."""
    if llm_client is None or not unresolved:
        return []
    toc_lines = []
    for idx, entry in enumerate(toc_entries, 1):
        page = entry.get("page")
        toc_lines.append(f"{idx}. {entry.get('title', '')}" + (f"\t{page}" if page is not None else ""))
    snippets = []
    for unit in units:
        lines = [ln.strip() for ln in (unit.get("text") or "").split("\n") if ln.strip()]
        if not lines:
            continue
        snippet = " / ".join(lines[:3])[:160]
        snippets.append(f"pdf_page {unit.get('pdf_page')}: {snippet}")
        if len(snippets) >= 120:
            break
    system = (
        "You align printed table-of-contents entries to PDF page numbers. "
        "Return JSON only: {\"chapters\": [{\"title\": string, \"pdf_page\": integer}]}. "
        "Use only page numbers present in the candidate snippets."
    )
    user = (
        "TOC entries:\n" + "\n".join(toc_lines)
        + "\n\nCandidate page openings:\n" + "\n".join(snippets)
    )
    raw = None
    try:
        # Prefer the JSON path: real endpoints get json_object + the
        # bounded/prefilled content-channel call instead of an unbounded raw
        # text completion on reasoning models.
        if hasattr(llm_client, "chat_json"):
            try:
                data = llm_client.chat_json(system=system, user=user, temperature=0.0)
                return _apply_llm_toc_data(data, toc_entries, units, existing_heads)
            except TypeError:
                pass
        if hasattr(llm_client, "chat_text"):
            try:
                raw = llm_client.chat_text(system=system, user=user, temperature=0.0)
            except TypeError:
                raw = llm_client.chat_text(system=system, user=user)
        else:
            return []
    except Exception as exc:
        logger.warning("TOC alignment LLM call failed: %s", exc)
        return []
    if raw is None or not str(raw).strip():
        return []
    try:
        from worker.common.llm_client import extract_json_object

        data = extract_json_object(str(raw))
    except Exception as exc:
        logger.warning("TOC alignment LLM returned unusable JSON: %s", exc)
        return []
    return _apply_llm_toc_data(data, toc_entries, units, existing_heads)


def _apply_llm_toc_data(
    data,
    toc_entries: list[dict],
    units: list[dict],
    existing_heads: list[dict],
) -> list[dict]:
    items = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        nested = data.get("chapters") or data.get("entries") or data.get("toc") or data.get("mapping")
        if isinstance(nested, list):
            items = nested
        elif isinstance(nested, dict):
            items = [{"title": k, "pdf_page": v} for k, v in nested.items()]
        else:
            numeric = all(isinstance(v, (int, str)) and str(v).strip().isdigit() for v in data.values())
            if numeric and data:
                items = [{"title": k, "pdf_page": v} for k, v in data.items()]
    if not items:
        return []
    page_to_ui = _unit_index_by_pdf_page(units)
    added: list[dict] = []
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            title = str(item[0]).strip()
            page = item[1]
        elif isinstance(item, dict):
            title = str(item.get("title") or item.get("entry") or item.get("name") or "").strip()
            page = item.get("pdf_page", item.get("page", item.get("page_number")))
        else:
            continue
        try:
            page_int = int(page)
        except (TypeError, ValueError):
            continue
        if not title or page_int not in page_to_ui:
            continue
        matched = _match_toc_entry(title, toc_entries, min_ratio=0.55)
        toc_title = matched[1]["title"] if matched else title
        ui = page_to_ui[page_int]
        hit = _find_title_line_in_unit(units[ui], title, min_ratio=0.55)
        if hit:
            line, end = hit[0], hit[1]
        else:
            brk = _find_section_break_in_unit(units[ui])
            if brk:
                line, end = brk
            else:
                lines = (units[ui].get("text") or "").split("\n")
                line = next((i for i, ln in enumerate(lines) if ln.strip()), 0)
                end = line
        head = _reuse_or_add_head(
            existing_heads, ui, line, end, toc_title, source="from_llm"
        )
        added.append(head)
    return added


def _match_head_to_toc(
    heads: list[dict],
    toc_entries: list[dict],
) -> tuple[dict[int, int], list[int]]:
    """Match existing heads to TOC entry indices; returns (head_to_entry, unresolved_indices)."""
    claimed_entries: set[int] = set()
    head_to_entry: dict[int, int] = {}
    for hi, head in enumerate(heads):
        title = head.get("title", "")
        label = head.get("label", "")
        found = _match_toc_entry(title, toc_entries, min_ratio=0.72, exclude=claimed_entries) if title else None
        if found is None and label:
            found = _match_toc_entry(label, toc_entries, min_ratio=0.85, exclude=claimed_entries)
            if found is not None:
                # A bare TOC label ('Introduction') confirms the section but
                # does not replace its printed subtitle title.
                idx, _entry = found
                claimed_entries.add(idx)
                head_to_entry[hi] = idx
                if isinstance(_entry.get("page"), int):
                    head["toc_page"] = _entry["page"]
                continue
        if found is None:
            continue
        idx, entry = found
        claimed_entries.add(idx)
        head_to_entry[hi] = idx
        if _should_prefer_toc_title(title, entry.get("title", "")):
            head["title"] = entry["title"]
        if isinstance(entry.get("page"), int):
            head["toc_page"] = entry["page"]
    unresolved = [i for i in range(len(toc_entries)) if i not in claimed_entries]
    return head_to_entry, unresolved


def _reconcile_toc(
    units: list[dict],
    toc_entries: list[dict],
    heads: list[dict],
    llm_client=None,
) -> tuple[list[dict], bool]:
    """Tier 2: reconcile printed TOC entries against body heads and folio alignment."""
    toc_entries = [
        e for e in (toc_entries or [])
        if e.get("title") and not _is_non_chapter_toc_title(e["title"])
    ]
    if not toc_entries:
        return heads, False
    page_to_ui = _unit_index_by_pdf_page(units)
    head_to_entry, unresolved = _match_head_to_toc(heads, toc_entries)

    # Anchor deltas from matched headings, plus printed folio numbers on pages.
    anchor_deltas: list[int] = []
    for hi, entry_idx in head_to_entry.items():
        printed = toc_entries[entry_idx].get("page")
        if not isinstance(printed, int):
            continue
        unit = units[heads[hi].get("unit", 0)] if units else None
        if unit and isinstance(unit.get("pdf_page"), int):
            anchor_deltas.append(unit["pdf_page"] - printed)
    folio_deltas: list[int] = []
    for unit in units:
        folio = _unit_printed_folio(unit)
        if folio is not None and isinstance(unit.get("pdf_page"), int):
            folio_deltas.append(unit["pdf_page"] - folio)

    delta, reliable = _consensus_delta(anchor_deltas + folio_deltas)
    avoid_units = {heads[hi].get("unit") for hi in head_to_entry if heads[hi].get("unit") is not None}
    if delta is not None and reliable:
        last_page = -10**9
        for idx in list(unresolved):
            entry = toc_entries[idx]
            if not isinstance(entry.get("page"), int):
                continue
            min_page = last_page if last_page > -10**8 else 1
            located = _locate_toc_entry_aligned(
                units, entry, delta, min_page=min_page, avoid_units=avoid_units
            )
            if located is None:
                continue
            ui, line, end = located
            mapped_page = units[ui]["pdf_page"]
            if mapped_page < last_page:
                continue
            head = _reuse_or_add_head(
                heads, ui, line, end, entry["title"], source="from_toc"
            )
            avoid_units.add(ui)
            last_page = mapped_page
            unresolved.remove(idx)

    # Deterministic body-title scan for whatever offset alignment did not resolve.
    if unresolved:
        remaining_entries = [toc_entries[i] for i in unresolved]
        existing_units = {h.get("unit") for h in heads}
        existing_titles = {h.get("title", "") for h in heads}
        body_hits = find_toc_matched_headings(
            units, remaining_entries, existing_units, existing_titles=existing_titles
        )
        for hit in body_hits:
            matched_idx = None
            for idx in list(unresolved):
                if _norm_title(toc_entries[idx]["title"]) == _norm_title(hit["title"]):
                    matched_idx = idx
                    break
            if matched_idx is None:
                found = _match_toc_entry(hit["title"], toc_entries, min_ratio=0.78, exclude=set())
                if found:
                    matched_idx = found[0]
            ui = hit["unit"]
            _reuse_or_add_head(
                heads, ui, hit.get("line", 0), hit.get("title_end", hit.get("line", 0) + 1),
                hit["title"], source="from_toc",
            )
            if matched_idx in unresolved:
                unresolved.remove(matched_idx)

    # Low-confidence escape hatch: one targeted LLM call for 3+ TOC entries.
    if unresolved and len(toc_entries) >= MIN_TOC_ENTRIES and llm_client is not None:
        added = _llm_align_toc(toc_entries, units, heads, unresolved, llm_client)
        if added:
            for idx in list(unresolved):
                entry = toc_entries[idx]
                if any(_norm_title(h.get("title", "")) == _norm_title(entry["title"]) for h in added):
                    unresolved.remove(idx)
    return heads, True


def _finalize_heads(found: list[dict], extras: list[dict], *, renumber: bool) -> list[dict]:
    """Merge, deduplicate overlapping heads, and renumber when new boundaries were added."""
    if not extras:
        return found
    merged = sorted(found + extras, key=lambda h: (h.get("unit", 0), h.get("line", 0)))
    deduped: list[dict] = []
    for h in merged:
        if deduped and deduped[-1].get("unit") == h.get("unit") and abs(deduped[-1].get("line", 0) - h.get("line", 0)) <= 2:
            prev = deduped[-1]
            if h.get("title") and _should_prefer_toc_title(prev.get("title", ""), h.get("title", "")):
                prev["title"] = h["title"]
            for key in ("from_toc", "from_outline", "from_geometry", "from_llm", "label", "unnumbered"):
                if h.get(key):
                    prev[key] = h[key]
            continue
        deduped.append(h)
    if renumber:
        seq = 0
        for h in deduped:
            if not h.get("unnumbered"):
                seq += 1
                h["number"] = seq
            elif seq > 0:
                h["number"] = seq + 1
    return deduped


def find_toc_matched_headings(
    units: list[dict],
    toc_entries: list[dict],
    existing_units: set[int],
    existing_titles: set[str] | None = None,
) -> list[dict]:
    """Locate chapter starts in body units by matching printed TOC titles (#39)."""
    if not toc_entries:
        return []
    claimed = {re.sub(r"[^a-z0-9]+", "", t.lower()) for t in (existing_titles or ())}
    remaining = [
        e for e in toc_entries
        if re.sub(r"[^a-z0-9]+", "", e["title"].lower()) not in claimed
    ]
    if not remaining:
        return []
    hits: list[dict] = []
    matched_titles: set[str] = set()
    for ui, u in enumerate(units):
        if ui in existing_units:
            continue
        lines = u["text"].split("\n")
        for li, ln in enumerate(lines):
            s = ln.strip()
            if len(s) < 8 or len(s) > 75:
                continue
            # Candidate must look like a standalone heading: either ALL-CAPS or short Title-Case.
            is_caps = _is_caps_heading_line(s)
            words = [w for w in re.findall(r"[A-Za-z]+", s) if len(w) > 3]
            is_title = (
                bool(words)
                and not re.search(r"[.!]$", s)
                and sum(1 for w in words if w[0].isupper()) / len(words) >= 0.75
            )
            if not (is_caps or is_title):
                continue
            # Also try joining with the next line for wrapped 2-line headings.
            probe = s
            end_li = li + 1
            toc_title = _match_toc_title(probe, remaining)
            if toc_title is None and li + 1 < len(lines):
                nxt = lines[li + 1].strip()
                if nxt and len(nxt) <= 60 and (_is_caps_heading_line(nxt) or nxt[0].isupper()):
                    toc_title = _match_toc_title(f"{s} {nxt}", remaining)
                    if toc_title is not None:
                        end_li = li + 2
            if toc_title is None or toc_title in matched_titles:
                continue
            matched_titles.add(toc_title)
            hits.append({
                "unit": ui,
                "line": li,
                "title_end": end_li,
                "number": 0,
                "title": toc_title,
                "from_toc": True,
            })
            break
    return hits


def _geom_line_map(unit: dict) -> dict[int, dict]:
    """Map text-line indices to their geometry entry (content match, then positional)."""
    geom = [g for g in (unit.get("geom") or []) if isinstance(g, dict)]
    if not geom:
        return {}
    lines = (unit.get("text") or "").split("\n")
    used: set[int] = set()
    mapping: dict[int, dict] = {}
    for i, line in enumerate(lines):
        key = _norm_title(line)
        if not key:
            continue
        match = None
        for j, g in enumerate(geom):
            if j in used:
                continue
            if _norm_title(str(g.get("text") or "")) == key:
                match = j
                break
        if match is not None:
            used.add(match)
            mapping[i] = geom[match]
        elif i < len(geom):
            mapping[i] = geom[i]
    return mapping


def find_geometry_headings(units: list[dict]) -> list[dict]:
    """Tier 3: layout geometry heading cues on embedded-text pages without TOC/outline.

    Uses font size relative to the weighted-median body size, centered/indented
    x-position, and vertical gaps (geom shape: x, y, size, text). Requires at
    least two headings on distinct pages so one display line never splits a book.
    """
    if not units or not any(u.get("geom") for u in units):
        return []
    weighted: list[tuple[float, int]] = []
    xs: list[tuple[float, int]] = []
    spacings: list[float] = []
    for unit in units:
        lines = (unit.get("text") or "").split("\n")
        gmap = _geom_line_map(unit)
        prev_body_y = None
        for i, line in enumerate(lines):
            if not line.strip():
                continue
            g = gmap.get(i)
            if not g or g.get("size") is None:
                continue
            size = float(g.get("size") or 0)
            if size <= 0:
                continue
            weight = len(line.strip())
            weighted.append((size, weight))
            x = g.get("x")
            if isinstance(x, (int, float)):
                xs.append((float(x), weight))
            y = g.get("y")
            if isinstance(y, (int, float)):
                if prev_body_y is not None and y > prev_body_y:
                    spacings.append(float(y - prev_body_y))
                prev_body_y = float(y)
    if not weighted:
        return []

    def _wmedian(items: list[tuple[float, int]]) -> float:
        ordered = sorted(items)
        total = sum(w for _, w in ordered) or 1
        cum = 0
        for val, weight in ordered:
            cum += weight
            if cum * 2 >= total:
                return val
        return ordered[-1][0]

    body_size = _wmedian(weighted)
    body_left = _wmedian(xs) if xs else 0.0
    if spacings:
        ordered_sp = sorted(spacings)
        line_spacing = ordered_sp[len(ordered_sp) // 2]
    else:
        line_spacing = body_size * 1.2
    if line_spacing <= 0:
        line_spacing = body_size * 1.2
    sizes = {round(s, 2) for s, _ in weighted}
    if len(sizes) < 2:
        return []                                  # no typographic hierarchy to cue on

    def _heading_like(text: str) -> bool:
        s = text.strip()
        if len(s) < 3 or len(s) > 70:
            return False
        if len(s.split()) > 10:
            return False
        if _parse_ocr_roman(s) is not None:
            return False
        if not re.search(r"[A-Za-z]{3}", s):
            return False
        if s[-1] in ".!?" and not pageparts._mostly_upper(s) and len(s.split()) > 3:
            return False
        return True

    raw_heads: list[dict] = []
    for ui, unit in enumerate(units):
        lines = (unit.get("text") or "").split("\n")
        gmap = _geom_line_map(unit)
        nonempty = [i for i, ln in enumerate(lines) if ln.strip()]
        # Chapter boundaries live in the top block of a page.
        scan_indices = nonempty[:20]
        pos = 0
        while pos < len(scan_indices):
            i = scan_indices[pos]
            line = lines[i].strip()
            g = gmap.get(i)
            if not g or not _heading_like(line):
                pos += 1
                continue
            size = float(g.get("size") or 0)
            x = g.get("x")
            y = g.get("y")
            prev_y = None
            if pos > 0:
                pg = gmap.get(scan_indices[pos - 1])
                if pg and isinstance(pg.get("y"), (int, float)):
                    prev_y = float(pg["y"])
            size_cue = size >= body_size * 1.25 and size >= body_size + 1.5
            center_cue = (
                isinstance(x, (int, float))
                and size >= body_size * 1.02
                and (float(x) - body_left) >= 18.0
                and len(line.split()) <= 8
            )
            gap_cue = (
                isinstance(y, (int, float))
                and prev_y is not None
                and (float(y) - prev_y) >= line_spacing * 1.6
                and len(line.split()) <= 8
            )
            if not (size_cue or center_cue or gap_cue):
                pos += 1
                continue
            # Skip headings that the existing regex detectors already own.
            if heading_number(line, 1) is not None or unnumbered_section_number(line, 1) is not None:
                pos += 1
                continue
            block = [line]
            start_idx = i
            end_idx = i + 1
            pos += 1
            while pos < len(scan_indices) and len(block) < 3:
                j = scan_indices[pos]
                if j != end_idx:
                    break
                nxt = lines[j].strip()
                ng = gmap.get(j)
                if not ng or not _heading_like(nxt):
                    break
                nsize = float(ng.get("size") or 0)
                if nsize < max(body_size * 1.12, size * 0.72):
                    break
                block.append(nxt)
                end_idx = j + 1
                pos += 1
            title = heading_title(block)
            if not title or len(re.sub(r"[^A-Za-z]", "", title)) < 3:
                continue
            raw_heads.append({
                "unit": ui,
                "line": start_idx,
                "title_end": end_idx,
                "number": len(raw_heads) + 1,
                "title": title,
                "from_geometry": True,
            })
    if len(raw_heads) < 2 or len({h["unit"] for h in raw_heads}) < 2:
        return []
    return raw_heads


def find_headings(
    units,
    toc_entries: list[dict] | None = None,
    outline: list[dict] | None = None,
    llm_client=None,
):
    """Find chapter boundaries with the 3-tier cascade (#39).

    Tier 1 — PDF outline/bookmarks (3+ entries on distinct pages), validated
    against body text.
    Tier 2 — printed TOC always reconciled alongside in-body headings, using a
    consensus folio-to-PDF page offset and ±2-page search; unresolved TOCs of
    3+ entries get one targeted LLM call when a client is supplied.
    Tier 3 — in-body CHAPTER/Lesson, bare Roman-numeral and unnumbered section
    headings plus layout-geometry (font size / centered / vertical-gap) cues.

    A heading whose number does not rise (a table-of-contents entry that came before the real chapter) is replaced by the
    later one. With no heading at all the whole body is one chapter ('synthetic')."""
    found = []
    for ui, u in enumerate(units):
        lines = u["text"].split("\n")
        shown = 0
        for li, ln in enumerate(lines):
            if ln.strip():
                shown += 1
            if shown > 12:
                break
            got = heading_number(ln, (found[-1]["number"] + 1) if found else 1)
            split_after = None
            if got is None and is_chapter_word(ln.strip()):
                # 'CHAPTER' and its number can be set on separate lines (issue #84,
                # The Abilities of Man pp. 13/16/38): read the number from the next
                # non-blank line so the chapter is not missed.
                for j in range(li + 1, len(lines)):
                    tok = lines[j].strip()
                    if not tok:
                        continue
                    if len(tok) <= 8 and re.fullmatch(r"[A-Za-z]+|\d+", tok):
                        n_split = chapter_number(tok.upper())
                        if n_split is not None:
                            got = (n_split, False)
                            split_after = j
                    break
            inline_title = None
            if got is None:
                inline = _inline_chapter_heading(ln)
                if inline is not None:
                    got = (inline[0], False)
                    inline_title = inline[1]
            if got is None:
                # Check for unnumbered section headings (Introduction, Part I, etc.)
                unum = unnumbered_section_number(ln, (found[-1]["number"] + 1) if found else 1)
                from_book_phrase = False
                if unum is None:
                    unum = _book_phrase_heading(lines, li, (found[-1]["number"] + 1) if found else 1)
                    from_book_phrase = unum is not None
                if unum is not None:
                    n, label = unum
                    if any(prev.get("unnumbered") and prev.get("label", "").casefold() == label.casefold()
                           for prev in found):
                        continue        # a running header reprinted this section's title: not a second section (issue #84)
                    k = li + 1
                    while k < len(lines) and not lines[k].strip():
                        k += 1
                    # Title lines after the heading: upper-case lines only
                    # (the title of 'INTRODUCTION' is 'HISTORIAN'S TESTAMENT',
                    # set in caps; the first mixed-case line is body text).
                    title = []
                    while k < len(lines) and lines[k].strip() and len(title) < 3:
                        line_text = lines[k].strip()
                        if is_chapter_word(line_text) or heading_number(line_text, (found[-1]["number"] + 1) if found else 1) is not None:
                            break       # a chapter heading follows on this page: not part of this section's title (issue #84)
                        if not pageparts._mostly_upper(line_text):
                            break
                        if len(line_text) > 50:
                            break
                        title.append(line_text)
                        k += 1
                    # A matched line like 'BOOK CAME' can be the middle of a
                    # longer all-caps heading ('HOW THIS BOOK CAME TO BE').
                    # Include the matched line and preceding caps lines in the
                    # title so the TOC gets the whole heading, not a fragment
                    # (issue #218 reopened).
                    j = li - 1
                    mid_heading = (
                        j >= 0 and lines[j].strip() and len(lines[j].strip()) <= 50
                        and pageparts._mostly_upper(lines[j])
                    )
                    if (title or from_book_phrase) and mid_heading and pageparts._mostly_upper(lines[li]):
                        title.insert(0, lines[li].strip())
                        while j >= 0 and lines[j].strip() and len(lines[j].strip()) <= 50 \
                                and pageparts._mostly_upper(lines[j]):
                            title.insert(0, lines[j].strip())
                            j -= 1
                    # The heading block starts at the first preceding caps line
                    # when the matched line is mid-heading ('HOW THIS' / 'BOOK CAME').
                    heading_start = j + 1 if ((title or from_book_phrase) and mid_heading and j + 1 < li) else li
                    h = {"unit": ui, "line": heading_start, "title_end": k, "number": n, "title": heading_title(title)}
                    readable = label_from_heading_line(label)
                    if not h["title"]:
                        h["title"] = label
                    elif readable and readable.casefold() != h["title"].casefold() \
                            and readable.casefold() in h["title"].casefold():
                        # A phrase inside the title is not a second spoken label,
                        # but the section keeps a label so it stays a named
                        # section (section-<slug>), never 'Chapter N' (#218).
                        readable = h["title"]
                    if readable:
                        h["label"] = readable
                    h["unnumbered"] = True
                    while found and found[-1]["number"] >= n and not found[-1].get("unnumbered"):
                        found.pop()
                        h["replaced_earlier"] = True
                    found.append(h)
                continue
            n, guessed = got
            if inline_title is not None:
                title = [inline_title]
                k = li + 1
            else:
                k = (split_after + 1) if split_after is not None else li + 1
                while k < len(lines) and not lines[k].strip():
                    k += 1
                title = []
                geom = u.get("geom") or []
                tall = None                        # height of the first title line, when line positions are known
                while k < len(lines) and lines[k].strip():
                    g = geom[k] if k < len(geom) else None
                    hgt = (g["y2"] - g["y"]) if g and "y2" in g else None
                    if tall and hgt and hgt < 0.8 * tall:
                        break                      # a much smaller line right under the title is a subheading or the text
                    tall = tall or hgt
                    # Stop at the first line that looks like body text (long, mixed-case sentence)
                    line_text = lines[k].strip()
                    # Stop at an epigraph/poem line: chapter opening quotes open with a
                    # quotation mark, chapter titles never do (Unfinished Victory ch.2,
                    # 'THE POUND OF FLESH' followed by '"When we've wound up the watch...').
                    if line_text and line_text[0] in "\u201c\u201d\u2018\u2019\"'":
                        break
                    if len(line_text) > 40 and not pageparts._mostly_upper(line_text) and "." in line_text:
                        break
                    # Stop if the line looks like a full sentence (has punctuation, not a title)
                    if len(line_text) > 10 and any(c in line_text for c in ".!?") and not pageparts._mostly_upper(line_text):
                        break
                    # Stop if the line is very long (likely body text, not a title)
                    if len(line_text) > 50:
                        break
                    title.append(line_text)
                    k += 1
                if len(" ".join(title)) > 100:        # no blank line after the title: keep the leading upper-case lines only
                    keep = 1
                    while keep < len(title) and keep < 3 and pageparts._mostly_upper(title[keep]):
                        keep += 1
                    k = k - (len(title) - keep)
                    title = title[:keep]
            h = {"unit": ui, "line": li, "title_end": k, "number": n, "title": heading_title(title)}
            if not h["title"]:
                h["title"] = f"Chapter {n}"
            if lesson_number(ln):                 # spoken as printed ('The First Lesson'), not as 'Chapter One'
                readable = label_from_heading_line(ln)
                if readable:
                    h["label"] = readable
                h["title"] = re.sub(r"(?<!\.)\.$", "", h["title"])     # 'The Coming of the Master.': the heading's own full stop
            if guessed:
                h["guessed"] = True
            while found and found[-1]["number"] >= n and not found[-1].get("unnumbered"):      # the earlier one was a contents entry or a misread
                found.pop()
                h["replaced_earlier"] = True
            found.append(h)
            break

    # Tier 1: a real PDF outline (3+ entries on distinct logical pages) is
    # the primary chapter boundary signal, validated against body text.
    outline_heads = _find_outline_headings(units, outline)
    if outline_heads:
        outline_units = {h["unit"] for h in outline_heads}
        kept = [
            h for h in found
            if h.get("unnumbered") and h.get("unit") not in outline_units
        ]
        return _finalize_heads(kept, outline_heads, renumber=True)

    has_explicit_numbered = any(not h.get("unnumbered") for h in found)
    base_heads = list(found)
    added_heads: list[dict] = []
    if not has_explicit_numbered:
        added_heads.extend(find_roman_headings(units))
        # Tier 3 geometry cues run when there is neither an outline nor a
        # printed TOC to reconcile against.
        if not toc_entries:
            added_heads.extend(find_geometry_headings(units))
    if added_heads:
        base_heads = _finalize_heads(base_heads, added_heads, renumber=True)

    # Tier 2: printed TOC reconciliation ALWAYS runs when a TOC exists, even
    # alongside explicit CHAPTER headings (issue #39).
    if toc_entries:
        before_ids = {id(h) for h in base_heads}
        base_heads, _used_toc = _reconcile_toc(
            units, toc_entries, base_heads, llm_client=llm_client
        )
        new_heads = [h for h in base_heads if id(h) not in before_ids]
        if new_heads:
            old_heads = [h for h in base_heads if id(h) in before_ids]
            base_heads = _finalize_heads(old_heads, new_heads, renumber=True)
    found = base_heads

    if not found:
        sizes = [len(re.sub(r"\s", "", u["text"])) for u in units]
        filled = sorted(n for n in sizes if n >= 20)
        floor = max(40, 0.4 * filled[len(filled) // 2]) if filled else 0      # a page with 40% of the median text or more is body
        for ui, n in enumerate(sizes):
            if filled and n >= floor:
                return [{"unit": ui, "line": -1, "title_end": 0, "number": 1, "title": "The Complete Text", "synthetic": True}]
    return found


def toc_chapters(units, before_unit):
    """Chapter lines of the table of contents, read from the units before the first chapter: [(roman, title, page)]."""
    lines = []
    for u in units[:before_unit]:
        lines += u["text"].split("\n")
    out = []
    for i, ln in enumerate(lines):
        m = re.match(r"^\s*([IVX]+)\.\s+(.+?)\s*\.{3,}\s*(\d+)?\s*$", ln)
        if not m:
            continue
        page = m.group(3)
        if page is None and i + 1 < len(lines) and re.match(r"^\s*\d+\s*$", lines[i + 1]):
            page = lines[i + 1].strip()
        out.append((chapter_number(m.group(1)), _title_case(m.group(2)), int(page) if page else None))
    return out


def toc_lesson_lines(units, before_unit):
    """Contents lines of a lessons book, 'The First Lesson.……… The Coming of the Master.': {number: (title, None)}.
    These contents carry no page numbers."""
    out = {}
    for u in units[:before_unit]:
        for ln in u["text"].split("\n"):
            m = TOC_LESSON_RE.match(ln)
            if not m:
                continue
            n = lesson_number(m.group(1))
            title = re.sub(r"(?<!\.)\.$", "", re.sub(r"\s+", " ", m.group(2)).strip())
            if n and n not in out and len(re.sub(r"[^A-Za-z]", "", title)) >= 4:
                out[n] = (title, None)
    return out


def unknown_words(text):
    """How many words of a title the spelling dictionary does not know (used to choose between two readings of one title)."""
    from worker.prep import cleanup
    return sum(1 for w in re.findall(r"[A-Za-z]+", text) if len(w) > 2 and not cleanup.known(w))


def toc_chapter_lines(units, before_unit):
    """Contents in the form 'CHAPTER V.' on one line and 'Title ........ 20' on the next: {number: (title, page)}."""
    lines = []
    for u in units[:before_unit]:
        lines += [ln for ln in u["text"].split("\n") if ln.strip()]
    out, last = {}, 0
    for i, ln in enumerate(lines[:-1]):
        got = heading_number(ln, last + 1)
        if got is None or not re.search(r"\.{3,}", lines[i + 1]):
            continue
        title = re.split(r"\s*\.{3,}", lines[i + 1].strip())[0].strip(" .,")
        if len(re.sub(r"[^A-Za-z]", "", title)) >= 4 and got[0] not in out:
            out[got[0]] = (_title_case(re.sub(r"\s+", " ", title)), None)
            last = got[0]
    return out


def book_pages(units, title, running=()):
    """Printed page number of each unit (None if unknown). Printed numbers are read from headers/footers;
    a unit without one takes its neighbor's number plus or minus its distance."""
    printed = []
    for u in units:
        lines = u["text"].split("\n")
        z = pageparts.header_zone(lines, title, running)
        num = z[2] if z else None
        if num is None:
            f = pageparts.footer_number(lines)
            num = f[1] if f else None
        printed.append(num)
    anchors = [i for i, n in enumerate(printed) if n is not None]
    pages = []
    for i in range(len(units)):
        if printed[i] is not None:
            pages.append(printed[i])
            continue
        near = min(anchors, key=lambda a: (abs(a - i), a > i)) if anchors else None
        guess = printed[near] + (i - near) if near is not None else None
        pages.append(guess if guess and guess >= 1 else None)
    return pages, printed


# Guard: one chapter longer than this many pdf pages means the heading form was not recognised (Mystic Christianity, Actions
# run 200: 206 pages read as 'The Complete Text'). Measured on the books done so far: the longest real chapter is 10 pages
# (Science of Breath ch. 15), the longest lesson 22 pages (Mystic Christianity lessons 1 and 2); Clark is 34 pages in all
# with 6 chapters. 40 is about twice the longest chapter seen and leaves a short pamphlet free to be one piece.
SINGLE_CHAPTER_MAX_PAGES = 40


def single_chapter_limit(cfg):
    value = ((cfg or {}).get("structure") or {}).get("single_chapter_max_pages", SINGLE_CHAPTER_MAX_PAGES)
    return int(value)


def check_single_chapter(chapters, limit):
    """Raise SystemExit when the whole book came out as one chapter longer than `limit` pdf pages (0 = check off)."""
    if limit and len(chapters) == 1:
        first, last = chapters[0]["pdf_pages"]
        span = last - first + 1
        if span > limit:
            raise SystemExit(
                "only one chapter found ('%s', pdf pages %d-%d, %d pages), which is more than %d pages. The book's chapter "
                "headings were most likely not recognised (known forms: 'CHAPTER I', 'Chapter IV', 'The First Lesson', "
                "'LESSON 4'), and narrating it as one file would be wrong. Nothing was narrated. Fix the heading rule in "
                "_pipeline/pipeline/text/structure.py, or, if this book really is one long piece, set structure.single_chapter_max_pages "
                "(env AUDIOBOOK_SINGLE_CHAPTER_MAX_PAGES; 0 turns the check off) and run it again."
                % (chapters[0]["title"], first, last, span, limit))
