"""
Core parsing, CrossRef/OpenAlex verification, offline pre-check, and report formatting
using strictly the Python 3.9+ standard library.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import datetime
import difflib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_USER_AGENT = "citeaudit-cli/1.0.0 (+https://iloara.com/citeaudit)"

VALID_DOI_RE = re.compile(r"^10\.\d{4,9}/[-._;()/:A-Za-z0-9]+$")
EXTRACT_DOI_RE = re.compile(r"\b(10\.[A-Za-z0-9]{4,9}/[-._;()/:A-Za-z0-9]+)")
PLACEHOLDER_DOI_RE = re.compile(
    r"^(?:10\.(?:0000|1234|9999|xxxx)/|10\.1000/182$|10\.\d{4,9}/(?:xxxx|test|fake|example|0000))",
    re.IGNORECASE,
)

BIBTEX_ENTRY_TYPES = {
    "article",
    "inproceedings",
    "conference",
    "book",
    "incollection",
    "inbook",
    "misc",
    "phdthesis",
    "mastersthesis",
    "techreport",
    "unpublished",
    "online",
    "proceedings",
    "manual",
}

LATEX_CLEAN_MAP = {
    r"\&": "&",
    r"\%": "%",
    r"\_": "_",
    "---": "—",
    "--": "-",
    "~": " ",
}


@dataclasses.dataclass
class CitationRecord:
    index: int
    cite_key: str
    raw: str
    source_kind: str  # "bibtex" | "doi" | "text" | "ris"
    title: str = ""
    author: str = ""
    first_author_surname: str = ""
    year: str = ""
    doi: str = ""
    venue: str = ""
    entry_type: str = ""
    is_doi_only: bool = False
    raw_author_field: str = ""


@dataclasses.dataclass
class AuditMatch:
    title: str
    authors: List[str]
    first_author_family: str
    year: str
    venue: str
    doi: str
    url: str
    source: str
    retracted: bool = False


@dataclasses.dataclass
class AuditResult:
    index: int
    cite_key: str
    status: str  # Online: VERIFIED | MISMATCH | RETRACTED | HALLUCINATED ; Offline: OFFLINE_OK | OFFLINE_WARN | OFFLINE_INVALID
    similarity: float
    retracted: bool
    claimed: CitationRecord
    matched: Optional[AuditMatch]
    issues: List[str]
    canonical_bibtex: str = ""


JsonFetcher = Callable[[str], Optional[Dict[str, Any]]]


def configure_macos_proxy_if_needed() -> None:
    """Inherit macOS system HTTP(S) proxy when invoked from non-interactive shells if unset."""
    if sys.platform != "darwin":
        return
    if os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("http_proxy"):
        return
    try:
        proc = subprocess.run(
            ["/usr/sbin/scutil", "--proxy"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode != 0:
            return
        kv: Dict[str, str] = {}
        for raw_line in (proc.stdout or "").splitlines():
            line = raw_line.strip()
            if ":" in line and not line.startswith("ExceptionsList"):
                k, v = line.split(":", 1)
                kv[k.strip()] = v.strip()
        if kv.get("HTTPEnable") == "1" and kv.get("HTTPProxy") and kv.get("HTTPPort"):
            proxy = f"http://{kv['HTTPProxy']}:{kv['HTTPPort']}"
            os.environ.setdefault("HTTP_PROXY", proxy)
            os.environ.setdefault("http_proxy", proxy)
        if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSProxy") and kv.get("HTTPSPort"):
            sproxy = f"http://{kv['HTTPSProxy']}:{kv['HTTPSPort']}"
            os.environ.setdefault("HTTPS_PROXY", sproxy)
            os.environ.setdefault("https_proxy", sproxy)
    except Exception:
        pass


def strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def strip_latex_markup(text: str) -> str:
    s = text
    for k, v in LATEX_CLEAN_MAP.items():
        s = s.replace(k, v)
    s = re.sub(r"\\[\"'`^~=.uvHckbd]\{?([A-Za-z])\}?", r"\1", s)
    # Repeatedly unwrap \emph{...}, \textbf{...}, \textrm{...}
    for _ in range(3):
        next_s = re.sub(r"\\[A-Za-z]+\s*\{([^{}]*)\}", r"\1", s)
        if next_s == s:
            break
        s = next_s
    s = s.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", s).strip()


def normalize_for_match(text: str) -> str:
    s = strip_accents(text).lower()
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"[^\w\u4e00-\u9fff]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def clean_doi_string(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^doi\s*:\s*", "", s, flags=re.IGNORECASE)
    return s.strip().rstrip(".,;)]}>\"'")


def extract_doi(text: str) -> str:
    cleaned = re.sub(r"https?://(?:dx\.)?doi\.org/", " ", text, flags=re.IGNORECASE)
    m = EXTRACT_DOI_RE.search(cleaned)
    if m:
        return m.group(1).rstrip(".,;)]}>\"'")
    arxiv_m = re.search(r"\barxiv\s*:\s*(\d{4}\.\d{4,5})(?:v\d+)?\b", text, re.IGNORECASE)
    if arxiv_m:
        return f"10.48550/arXiv.{arxiv_m.group(1)}"
    return ""


def is_valid_doi_syntax(doi: str) -> Tuple[bool, str]:
    clean = clean_doi_string(doi)
    if not clean:
        return False, "Empty DOI"
    if PLACEHOLDER_DOI_RE.search(clean) or "xxxx" in clean.lower() or "..." in clean:
        return False, f"Placeholder or example DOI detected: {clean}"
    if not VALID_DOI_RE.match(clean):
        return False, f"Invalid DOI syntax: {clean}"
    return True, ""


def extract_year(text: str) -> str:
    # Prefer parenthesized year `(2021)` first, then standalone 4-digit year
    m_paren = re.search(r"\((19[2-9]\d|20[0-3]\d)[a-z]?\)", text)
    if m_paren:
        return m_paren.group(1)
    # Remove DOIs/URLs before scanning bare 4-digit numbers so `10.1109/2020.1984` doesn't mislead
    scrubbed = re.sub(r"https?://\S+|\b10\.\S+", " ", text)
    years = re.findall(r"\b(19[2-9]\d|20[0-3]\d)\b", scrubbed)
    return years[0] if years else ""


def extract_first_author_from_bibtex(author_str: str) -> str:
    if not author_str.strip():
        return ""
    # Split on BibTeX ` and `
    first_chunk = re.split(r"\s+and\s+", author_str.strip(), maxsplit=1, flags=re.IGNORECASE)[0]
    first_chunk = re.sub(r"\bet\s+al\.?.*$", "", first_chunk, flags=re.IGNORECASE).strip(" ,.")
    if not first_chunk:
        return ""
    if "," in first_chunk:
        surname = first_chunk.split(",", 1)[0].strip()
    else:
        tokens = [tok for tok in first_chunk.split() if not re.fullmatch(r"[A-Za-z]\.?", tok)]
        surname = tokens[-1] if tokens else first_chunk.split()[-1]
    return strip_accents(surname).lower().strip(".,;()[]{}")


def extract_first_author_from_plaintext(raw_ref: str) -> str:
    clean = re.sub(r"^(?:\[\d+\]|\(\d+\)|\d+\.\s+|[-*]\s+)\s*", "", raw_ref.strip())
    if not clean or re.match(r"^(?:https?://|doi\s*:|10\.)", clean, re.IGNORECASE):
        return ""
    # Take segment prior to `(YYYY)` or quoted title or GB/T marker
    head = re.split(r"\((?:19|20)\d{2}[a-z]?\)|[\"“”]", clean, maxsplit=1)[0].strip()
    if not head:
        return ""
    # Strip leading initials like `A. B. Vaswani` -> `Vaswani`
    head_no_leading_init = re.sub(r"^(?:[A-Z]\.\s*)+", "", head)
    first_seg = re.split(r"[,;]|(?:\s+and\s+)|&|\bet\s+al\b|[\.。]\s+", head_no_leading_init, maxsplit=1)[0].strip()
    if not first_seg:
        return ""
    # Remove trailing single-letter initials like `LeCun Y` or `VASWANI A B`
    tokens = [t for t in first_seg.split() if not re.fullmatch(r"[A-Z]{1,2}\.?", t)]
    if not tokens:
        # Handle uppercase `VASWANI A` where `VASWANI` is all-caps >2 letters and `A` is 1-2 letters
        raw_tokens = first_seg.split()
        long_tokens = [t for t in raw_tokens if len(t.rstrip(".")) >= 2 and not (len(raw_tokens) > 1 and t == raw_tokens[-1] and len(t.rstrip(".")) == 1)]
        candidate = long_tokens[0] if (len(raw_tokens) >= 2 and len(raw_tokens[-1].rstrip(".")) <= 2 and raw_tokens[0].isupper()) else (long_tokens[-1] if long_tokens else raw_tokens[0])
    else:
        # If original had comma (`Vaswani, A.`), `first_seg` is already the surname (`Vaswani` or `Van der Maaten`);
        # if original had `Kaiming He, ...`, `tokens` is `['Kaiming', 'He']` -> surname is `tokens[-1]`.
        if "," in head_no_leading_init and head_no_leading_init.find(",") == len(first_seg):
            # Check if `Kaiming He, Xiangyu Zhang` vs `Vaswani, A.`
            after_comma = head_no_leading_init[len(first_seg) + 1 :].strip()
            if re.match(r"^[A-Z]\.?(?:\s+[A-Z]\.?)?(?:$|[,;&\s])", after_comma):
                candidate = tokens[-1] if len(tokens) == 1 else " ".join(tokens)
            else:
                candidate = tokens[-1]
        else:
            candidate = tokens[-1]
    cand_norm = strip_accents(candidate).lower().strip(".,;()[]{}")
    return cand_norm if len(cand_norm) >= 2 else ""


def extract_candidate_title(raw_ref: str) -> str:
    clean = re.sub(r"^(?:\[[^\]]+\]|\(\d+\)|\d+\.\s+|[-*]\s+)\s*", "", raw_ref.strip())
    clean = re.sub(r"https?://\S+", "", clean)
    clean = re.sub(r"\bdoi\s*:\s*\S+", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\b10\.\d{4,9}/\S+", "", clean)

    # 1. GB/T 7714 `[J]`, `[C]`, `[M]`, `[D]`
    gb_m = re.search(
        r"(?:^|[\.。]\s*)([^\.。]{6,260}?)\s*\[(?:J|C|M|D|R|S|P|N|G|Z|EB/OL|DB/OL)\]",
        clean,
        re.IGNORECASE,
    )
    if gb_m:
        cand = re.sub(r"^.*?\bet\s+al\.?\s*", "", gb_m.group(1).strip(), flags=re.IGNORECASE).strip()
        if len(cand) >= 6:
            return cand

    # 2. Quoted title `"Attention is all you need,"`
    qm = re.search(r"[\"“”](.{6,260}?)[\"“”]", clean)
    if qm:
        return qm.group(1).strip().rstrip(".,;")

    # 3. APA `(2017). Title. Venue`
    apa_m = re.search(r"\((?:19|20)\d{2}[a-z]?\)\.\s*([^\.。]{6,260})", clean)
    if apa_m:
        return apa_m.group(1).strip()

    # 4. ACM `Authors. 2016. Title. In ...`
    acm_m = re.search(r"[\.。]\s*(?:19|20)\d{2}[a-z]?[\.。]\s*([^\.。]{6,260})", clean)
    if acm_m:
        return acm_m.group(1).strip()

    # 5. Period-separated segments skipping leading author initials like `A. Vaswani`
    collapsed_initials = re.sub(r"\b([A-Z])\.\s+", r"\1 ", clean)
    segments = [seg.strip() for seg in re.split(r"[\.。]\s+|//", collapsed_initials) if len(seg.strip()) >= 6]
    if len(segments) >= 2:
        if not re.fullmatch(r"\(?(?:19|20)\d{2}[a-z]?\)?", segments[1]):
            return segments[1].rstrip(".,;")
        if len(segments) >= 3:
            return segments[2].rstrip(".,;")
    return clean.strip().rstrip(".,;")[:220]


def _extract_bibtex_field(block: str, field_name: str, *, raw: bool = False) -> str:
    pattern = re.compile(rf"(?:^|[,{{\s]){re.escape(field_name)}\s*=\s*", re.IGNORECASE)
    m = pattern.search(block)
    if not m:
        return ""
    pos = m.end()
    while pos < len(block) and block[pos].isspace():
        pos += 1
    if pos >= len(block):
        return ""
    ch = block[pos]
    if ch == "{":
        depth = 0
        chars: List[str] = []
        for idx in range(pos, len(block)):
            c = block[idx]
            if c == "{":
                depth += 1
                if depth == 1:
                    continue
            elif c == "}":
                depth -= 1
                if depth == 0:
                    break
            if depth >= 1:
                chars.append(c)
        val = "".join(chars)
        return val.strip() if raw else strip_latex_markup(val)
    if ch == '"':
        chars = []
        idx = pos + 1
        while idx < len(block):
            c = block[idx]
            if c == '"' and block[idx - 1] != "\\":
                break
            chars.append(c)
            idx += 1
        val = "".join(chars)
        return val.strip() if raw else strip_latex_markup(val)
    m_bare = re.match(r"([^\s,}]+)", block[pos:])
    val = m_bare.group(1) if m_bare else ""
    return val.strip() if raw else strip_latex_markup(val)


def parse_bibtex(raw_text: str) -> List[CitationRecord]:
    records: List[CitationRecord] = []
    header_re = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s{}]+)\s*,")
    pos = 0
    idx_counter = 1

    while pos < len(raw_text):
        m = header_re.search(raw_text, pos)
        if not m:
            break
        entry_type = m.group(1).lower()
        cite_key = m.group(2).strip()
        brace_start = raw_text.find("{", m.start())
        depth = 0
        end_pos = len(raw_text)
        for i in range(brace_start, len(raw_text)):
            if raw_text[i] == "{":
                depth += 1
            elif raw_text[i] == "}":
                depth -= 1
                if depth == 0:
                    end_pos = i + 1
                    break
        block = raw_text[m.start() : end_pos]
        pos = end_pos

        if entry_type in {"comment", "preamble", "string"}:
            continue

        title = _extract_bibtex_field(block, "title")
        raw_author = _extract_bibtex_field(block, "author", raw=True)
        author = strip_latex_markup(raw_author)
        year_raw = _extract_bibtex_field(block, "year") or _extract_bibtex_field(block, "date")[:4]
        year = year_raw.strip()
        doi = clean_doi_string(_extract_bibtex_field(block, "doi"))
        if not doi:
            url_field = _extract_bibtex_field(block, "url")
            if "doi.org/" in url_field.lower():
                doi = clean_doi_string(url_field)
        eprint = _extract_bibtex_field(block, "eprint")
        if not doi and eprint and re.match(r"^\d{4}\.\d{4,5}(?:v\d+)?$", eprint):
            doi = f"10.48550/arXiv.{eprint.split('v')[0]}"

        venue = (
            _extract_bibtex_field(block, "journal")
            or _extract_bibtex_field(block, "booktitle")
            or _extract_bibtex_field(block, "publisher")
        )
        is_doi_only = bool(doi and not title)
        first_surname = extract_first_author_from_bibtex(author)

        records.append(
            CitationRecord(
                index=idx_counter,
                cite_key=cite_key,
                raw=re.sub(r"\s+", " ", block).strip(),
                source_kind="bibtex",
                title=title,
                author=author,
                first_author_surname=first_surname,
                year=year,
                doi=doi,
                venue=venue,
                entry_type=entry_type,
                is_doi_only=is_doi_only,
                raw_author_field=raw_author,
            )
        )
        idx_counter += 1

    return records


def _is_standalone_doi_token(line: str) -> Optional[str]:
    stripped = re.sub(r"^(?:\[\d+\]|\(\d+\)|\d+\.\s+|[-*]\s+)\s*", "", line.strip())
    if not stripped:
        return None
    arxiv_m = re.fullmatch(r"arxiv\s*:\s*(\d{4}\.\d{4,5})(?:v\d+)?\.?", stripped, re.IGNORECASE)
    if arxiv_m:
        return f"10.48550/arXiv.{arxiv_m.group(1)}"
    cand = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", stripped, flags=re.IGNORECASE)
    cand = re.sub(r"^doi\s*:\s*", "", cand, flags=re.IGNORECASE).strip().rstrip(".,;")
    if re.fullmatch(r"10\.[^\s]+", cand):
        return cand
    return None


def parse_references(raw_text: str) -> List[CitationRecord]:
    """
    Auto-detects and parses BibTeX (.bib), raw DOI lists, or plain-text reference lists.
    """
    if not raw_text or not raw_text.strip():
        return []

    # 1. BibTeX detection
    if "@" in raw_text and re.search(
        r"@(?:" + "|".join(BIBTEX_ENTRY_TYPES) + r")\s*\{",
        raw_text,
        re.IGNORECASE,
    ):
        bib_records = parse_bibtex(raw_text)
        if bib_records:
            return bib_records

    # 2. Line-oriented plain-text references & raw DOI lists
    raw_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip() and not ln.strip().startswith("# ")]
    # Check for explicit References heading in full-text Markdown/plain-text manuscripts
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    ref_start = 0
    for idx, ln in enumerate(lines):
        if re.match(
            r"^(?:#+\s*)?(?:\d+[\.\s]*)?(?:references|bibliography|works cited|参考文献|引用文献)\s*[:：]?$",
            ln,
            re.IGNORECASE,
        ):
            ref_start = idx + 1
    target_lines = [
        ln
        for ln in lines[ref_start:]
        if not ln.startswith("<!--") and not (ln.startswith("#") and len(ln) < 40)
    ]

    # Merge multi-line numbered entries while keeping standalone raw DOIs & single-line references separate
    numbered_re = re.compile(r"^(?:\[(\d+)\]|(\d+)\.\s+|\((\d+)\)|[-*]\s+)\s*(.+)$")
    items: List[str] = []
    current = ""

    for ln in target_lines:
        if ln.startswith("//"):
            continue
        solo_doi = _is_standalone_doi_token(ln)
        if solo_doi is not None:
            if current:
                items.append(current.strip())
                current = ""
            items.append(ln)
            continue

        m_num = numbered_re.match(ln)
        if m_num:
            if current:
                items.append(current.strip())
            current = ln
        else:
            if len(ln) >= 22 and (re.search(r"(?:19|20)\d{2}", ln) or "10." in ln or "." in ln):
                if current:
                    items.append(current.strip())
                    current = ""
                items.append(ln)
            elif current:
                current += " " + ln

    if current:
        items.append(current.strip())

    records: List[CitationRecord] = []
    for item in items:
        solo_doi = _is_standalone_doi_token(item)
        idx = len(records) + 1
        if solo_doi is not None:
            records.append(
                CitationRecord(
                    index=idx,
                    cite_key=f"doi_{idx}",
                    raw=item,
                    source_kind="doi",
                    title="",
                    author="",
                    first_author_surname="",
                    year="",
                    doi=solo_doi,
                    is_doi_only=True,
                )
            )
            continue

        if len(item) < 12:
            continue

        doi = extract_doi(item)
        year = extract_year(item)
        title = extract_candidate_title(item)
        first_author = extract_first_author_from_plaintext(item)
        records.append(
            CitationRecord(
                index=idx,
                cite_key=f"ref_{idx}",
                raw=item,
                source_kind="text",
                title=title,
                author="",
                first_author_surname=first_author,
                year=year,
                doi=doi,
                is_doi_only=False,
            )
        )

    return records


def make_default_http_fetcher(
    *,
    mailto: str = "",
    timeout: float = 10.0,
) -> JsonFetcher:
    configure_macos_proxy_if_needed()
    ua = DEFAULT_USER_AGENT
    if mailto:
        ua = f"citeaudit-cli/1.0.0 (+https://iloara.com/citeaudit; mailto:{mailto})"

    cache: Dict[str, Optional[Dict[str, Any]]] = {}
    lock = threading.Lock()

    def fetch(url: str) -> Optional[Dict[str, Any]]:
        with lock:
            if url in cache:
                return cache[url]

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": ua,
                "Accept": "application/json",
            },
        )
        result: Optional[Dict[str, Any]] = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if resp.status == 200:
                        raw_bytes = resp.read()
                        result = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
                        break
            except urllib.error.HTTPError as err:
                if err.code == 404:
                    result = None
                    break
                if err.code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(0.4)
                    continue
                break
            except Exception:
                if attempt == 0:
                    time.sleep(0.2)
                    continue
                break

        with lock:
            cache[url] = result
        return result

    return fetch


def _is_crossref_retracted(item: Dict[str, Any], title: str) -> bool:
    if re.match(r"^\s*(?:retracted(?:\s+article)?|retraction|withdrawn)\s*[:\-]", title, re.IGNORECASE):
        return True
    for upd in item.get("update-to") or []:
        utype = str(upd.get("type", "")).lower()
        if "retract" in utype or "withdraw" in utype:
            return True
    relation = item.get("relation") or {}
    for rel_key in ("is-retracted-by", "retracted-by"):
        if relation.get(rel_key):
            return True
    return False


def _parse_crossref_work(item: Dict[str, Any], fallback_doi: str = "", source_label: str = "CrossRef") -> AuditMatch:
    title = strip_latex_markup(((item.get("title") or [""])[0] or "").strip())
    pub_year = ""
    for date_key in ("published-print", "published-online", "issued", "created"):
        parts = (item.get(date_key) or {}).get("date-parts") or [[]]
        if parts and parts[0] and parts[0][0]:
            pub_year = str(parts[0][0])
            break

    authors: List[str] = []
    first_family = ""
    for idx, a in enumerate((item.get("author") or [])[:8]):
        family = (a.get("family") or "").strip()
        given = (a.get("given") or "").strip()
        org_name = (a.get("name") or "").strip()
        if idx == 0:
            first_family = strip_accents(family or org_name).lower()
        full = f"{family}, {given}".strip(", ") if (family or given) else org_name
        if full:
            authors.append(full)

    doi_val = (item.get("DOI") or fallback_doi or "").strip()
    venue = ((item.get("container-title") or [""])[0] or "").strip()
    if not venue and "arxiv" in doi_val.lower():
        venue = "arXiv"

    return AuditMatch(
        title=title,
        authors=authors,
        first_author_family=first_family,
        year=pub_year,
        venue=venue,
        doi=doi_val,
        url=f"https://doi.org/{doi_val}" if doi_val else (item.get("URL") or ""),
        source=source_label,
        retracted=_is_crossref_retracted(item, title),
    )


def _parse_openalex_work(work: Dict[str, Any]) -> AuditMatch:
    title = (work.get("title") or work.get("display_name") or "").strip()
    pub_year = str(work.get("publication_year") or "")
    authors: List[str] = []
    first_family = ""

    for idx, ship in enumerate((work.get("authorships") or [])[:8]):
        disp = ((ship.get("author") or {}).get("display_name") or "").strip()
        if disp:
            authors.append(disp)
            if idx == 0:
                tokens = [t for t in disp.split() if not re.fullmatch(r"[A-Za-z]\.?", t)]
                fam = tokens[-1] if tokens else disp
                first_family = strip_accents(fam).lower()

    doi_raw = (work.get("doi") or "").strip()
    doi_clean = clean_doi_string(doi_raw) if doi_raw else ""
    venue = (((work.get("primary_location") or {}).get("source") or {}).get("display_name") or "").strip()
    retracted = bool(work.get("is_retracted")) or bool(
        re.match(r"^\s*(?:retracted(?:\s+article)?|retraction|withdrawn)\s*[:\-]", title, re.IGNORECASE)
    )

    return AuditMatch(
        title=title,
        authors=authors,
        first_author_family=first_family,
        year=pub_year,
        venue=venue,
        doi=doi_clean,
        url=f"https://doi.org/{doi_clean}" if doi_clean else (work.get("id") or ""),
        source="OpenAlex",
        retracted=retracted,
    )


def compute_title_similarity(claimed_title: str, candidate_title: str) -> float:
    norm_a = normalize_for_match(claimed_title)
    norm_b = normalize_for_match(candidate_title)
    if not norm_a or not norm_b:
        return 0.0
    ratio = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()
    # Handle subtitle truncation (`Attention Is All You Need` vs `Attention Is All You Need: ...`)
    if len(norm_a) >= 16 and len(norm_b) >= 16 and (norm_a in norm_b or norm_b in norm_a):
        len_ratio = min(len(norm_a), len(norm_b)) / max(len(norm_a), len(norm_b))
        if len_ratio >= 0.72:
            ratio = max(ratio, 0.94)
    return ratio


def _first_author_matches(claimed_surname: str, match: AuditMatch, raw_ref: str) -> bool:
    if not claimed_surname and not match.authors:
        return True
    first_author_str = strip_accents(match.authors[0]).lower() if match.authors else ""
    reg_family = match.first_author_family
    if not first_author_str and not reg_family:
        return True

    if claimed_surname:
        # Token match or compound surname substring match
        reg_tokens = [t for t in re.split(r"[\s,.\-]+", f"{reg_family} {first_author_str}") if len(t) >= 2]
        claimed_tokens = [t for t in re.split(r"[\s,.\-]+", claimed_surname) if len(t) >= 2]
        if any(ct in reg_tokens for ct in claimed_tokens):
            return True
        if len(claimed_surname) >= 4 and (claimed_surname in first_author_str or (reg_family and reg_family in claimed_surname)):
            return True
        return False

    # Fallback when no structured first_author_surname was extracted: check if registry family appears in raw citation
    if reg_family and len(reg_family) >= 2:
        norm_raw = normalize_for_match(raw_ref)
        return bool(re.search(rf"\b{re.escape(reg_family)}\b", norm_raw))
    return True


def build_canonical_bibtex(cite_key: str, match: Optional[AuditMatch]) -> str:
    if not match or not match.title:
        return ""
    safe_key = re.sub(r"[^A-Za-z0-9_:\-]", "", cite_key) or "verified_ref"
    if safe_key.startswith(("ref_", "doi_")):
        fam = re.sub(r"[^A-Za-z0-9]", "", match.first_author_family or "author")
        yr = match.year or "nd"
        first_word = re.sub(r"[^A-Za-z0-9]", "", (match.title.split()[0] if match.title.split() else "work")).lower()
        safe_key = f"{fam}{yr}{first_word}"

    authors_bib = " and ".join(match.authors) if match.authors else "Unknown"
    lines = [
        f"@article{{{safe_key},",
        f"  title = {{{match.title}}},",
        f"  author = {{{authors_bib}}},",
        f"  journal = {{{match.venue or 'Academic Venue'}}},",
        f"  year = {{{match.year or 'n.d.'}}},",
    ]
    if match.doi:
        lines.append(f"  doi = {{{match.doi}}},")
    if match.url:
        lines.append(f"  url = {{{match.url}}}")
    lines.append("}")
    return "\n".join(lines)


def _audit_reference_offline(rec: CitationRecord) -> AuditResult:
    issues: List[str] = []
    invalid = False
    current_year = datetime.datetime.now(datetime.timezone.utc).year

    if rec.doi:
        ok_doi, reason = is_valid_doi_syntax(rec.doi)
        if not ok_doi:
            issues.append(reason)
            invalid = True

    if not rec.is_doi_only:
        if not rec.title or len(rec.title.strip()) < 4:
            issues.append("Missing or unparseable citation title.")
            invalid = True
        if not rec.year:
            issues.append("Missing publication year.")
        elif not re.fullmatch(r"\d{4}", rec.year):
            issues.append(f"Invalid year format: '{rec.year}'.")
            invalid = True
        else:
            yr_int = int(rec.year)
            if yr_int < 1700 or yr_int > current_year + 1:
                issues.append(f"Implausible publication year: {yr_int}.")
                invalid = True

    if rec.source_kind == "bibtex":
        if re.search(r"\bet\s+al\.?\b", rec.raw_author_field, re.IGNORECASE):
            issues.append("BibTeX author field contains literal 'et al.' instead of 'and others' (common LLM artifact).")
        if not rec.author:
            issues.append("Missing BibTeX author field.")

    if invalid:
        status = "OFFLINE_INVALID"
    elif issues:
        status = "OFFLINE_WARN"
    else:
        status = "OFFLINE_OK"

    return AuditResult(
        index=rec.index,
        cite_key=rec.cite_key,
        status=status,
        similarity=100.0 if status == "OFFLINE_OK" else 0.0,
        retracted=False,
        claimed=rec,
        matched=None,
        issues=issues,
        canonical_bibtex="",
    )


def audit_reference(
    rec: CitationRecord,
    *,
    offline: bool = False,
    fetcher: Optional[JsonFetcher] = None,
) -> AuditResult:
    """
    Audits a single CitationRecord either offline (syntax & anomaly pre-check)
    or online against CrossRef and OpenAlex REST APIs.
    """
    if offline:
        return _audit_reference_offline(rec)

    get_json = fetcher or make_default_http_fetcher()

    best_match: Optional[AuditMatch] = None
    best_sim = 0.0
    doi_resolved_match: Optional[AuditMatch] = None
    doi_title_sim = 0.0

    # 1. Direct DOI resolution against CrossRef (and OpenAlex fallback / retraction enrichment)
    if rec.doi:
        ok_syntax, syntax_err = is_valid_doi_syntax(rec.doi)
        if ok_syntax:
            encoded_doi = urllib.parse.quote(rec.doi, safe="")
            cr_doi_data = get_json(f"https://api.crossref.org/works/{encoded_doi}")
            if cr_doi_data and isinstance(cr_doi_data.get("message"), dict):
                doi_resolved_match = _parse_crossref_work(
                    cr_doi_data["message"],
                    fallback_doi=rec.doi,
                    source_label="CrossRef (DOI)",
                )

            # Enrich retraction flag or resolve arXiv/DataCite DOIs via OpenAlex DOI endpoint
            oa_doi_data = get_json(f"https://api.openalex.org/works/https://doi.org/{encoded_doi}")
            if oa_doi_data and isinstance(oa_doi_data, dict) and (oa_doi_data.get("id") or oa_doi_data.get("title")):
                oa_doi_match = _parse_openalex_work(oa_doi_data)
                if doi_resolved_match is None:
                    doi_resolved_match = oa_doi_match
                    doi_resolved_match.source = "OpenAlex (DOI)"
                elif oa_doi_match.retracted and not doi_resolved_match.retracted:
                    doi_resolved_match.retracted = True
                    doi_resolved_match.source = "CrossRef + OpenAlex (Retraction)"

            if doi_resolved_match is not None:
                if rec.is_doi_only or not rec.title:
                    best_match = doi_resolved_match
                    best_sim = 1.0
                else:
                    doi_title_sim = compute_title_similarity(rec.title, doi_resolved_match.title)
                    if normalize_for_match(doi_resolved_match.title) and (
                        normalize_for_match(doi_resolved_match.title) in normalize_for_match(rec.raw)
                    ):
                        doi_title_sim = max(doi_title_sim, 0.96)
                    if doi_title_sim >= 0.75:
                        best_match = doi_resolved_match
                        best_sim = doi_title_sim

    # Handle raw DOI-only entries deterministically without noisy bibliographic text search
    if rec.is_doi_only:
        if best_match is None:
            ok_syntax, syntax_err = is_valid_doi_syntax(rec.doi)
            msg = syntax_err if not ok_syntax else f"DOI {rec.doi} not found in CrossRef or OpenAlex."
            return AuditResult(
                index=rec.index,
                cite_key=rec.cite_key,
                status="HALLUCINATED",
                similarity=0.0,
                retracted=False,
                claimed=rec,
                matched=None,
                issues=[msg],
                canonical_bibtex="",
            )
        if best_match.retracted:
            return AuditResult(
                index=rec.index,
                cite_key=rec.cite_key,
                status="RETRACTED",
                similarity=100.0,
                retracted=True,
                claimed=rec,
                matched=best_match,
                issues=[f"RETRACTED WORK: '{best_match.title}' ({best_match.doi}) is officially retracted."],
                canonical_bibtex=build_canonical_bibtex(rec.cite_key, best_match),
            )
        return AuditResult(
            index=rec.index,
            cite_key=rec.cite_key,
            status="VERIFIED",
            similarity=100.0,
            retracted=False,
            claimed=rec,
            matched=best_match,
            issues=[],
            canonical_bibtex=build_canonical_bibtex(rec.cite_key, best_match),
        )

    # 2. CrossRef bibliographic search when DOI was absent, 404, or mismatched title
    if best_sim < 0.85 and rec.title:
        query_seed = " ".join(p for p in [rec.title, rec.first_author_surname, rec.year] if p).strip()
        q_enc = urllib.parse.quote(query_seed[:260])
        cr_search = get_json(f"https://api.crossref.org/works?query.bibliographic={q_enc}&rows=4")
        if cr_search and isinstance(cr_search.get("message"), dict):
            for item in cr_search["message"].get("items") or []:
                cand = _parse_crossref_work(item, source_label="CrossRef")
                if not cand.title:
                    continue
                sim = compute_title_similarity(rec.title, cand.title)
                year_bonus = 0.015 if (rec.year and cand.year == rec.year and sim >= 0.86) else 0.0
                if sim + year_bonus > best_sim:
                    best_sim = min(1.0, sim)
                    best_match = cand

    # 3. OpenAlex bibliographic search (essential for NeurIPS/ICML/ICLR/arXiv & retraction enrichment)
    need_openalex = best_sim < 0.88 or (
        best_match is not None
        and rec.year
        and best_match.year
        and rec.year != best_match.year
    )
    if need_openalex and rec.title:
        oa_q = urllib.parse.quote(rec.title[:220])
        oa_search = get_json(f"https://api.openalex.org/works?search={oa_q}&per-page=5")
        if oa_search and isinstance(oa_search.get("results"), list):
            for work in oa_search["results"]:
                cand = _parse_openalex_work(work)
                if not cand.title:
                    continue
                sim = compute_title_similarity(rec.title, cand.title)
                year_bonus = 0.02 if (rec.year and cand.year == rec.year and sim >= 0.86) else 0.0
                if best_match is not None and sim >= 0.88 and cand.retracted and not best_match.retracted:
                    best_match.retracted = True
                if sim + year_bonus > best_sim:
                    best_sim = min(1.0, sim)
                    best_match = cand

    # 4. Verdict classification
    issues: List[str] = []
    sim_pct = round(best_sim * 100.0, 1)

    # Retraction takes highest priority when the work matches
    if best_match is not None and best_match.retracted and best_sim >= 0.80:
        issues.append(
            f"RETRACTED WORK: '{best_match.title}' ({best_match.doi or best_match.source}) is flagged as retracted."
        )
        return AuditResult(
            index=rec.index,
            cite_key=rec.cite_key,
            status="RETRACTED",
            similarity=sim_pct,
            retracted=True,
            claimed=rec,
            matched=best_match,
            issues=issues,
            canonical_bibtex=build_canonical_bibtex(rec.cite_key, best_match),
        )

    # Strong title match -> check DOI, year, and first-author metadata accuracy
    if best_match is not None and best_sim >= 0.82:
        if rec.doi:
            if doi_resolved_match is None:
                issues.append(
                    f"DOI mismatch: cited DOI '{rec.doi}' does not exist; canonical DOI is '{best_match.doi or 'none'}'."
                )
            elif best_match.doi and rec.doi.lower() != best_match.doi.lower() and doi_title_sim < 0.75:
                issues.append(
                    f"DOI mismatch: cited DOI '{rec.doi}' belongs to '{doi_resolved_match.title[:70]}', whereas this paper's DOI is '{best_match.doi}'."
                )

        if rec.year and best_match.year and rec.year.isdigit() and best_match.year.isdigit():
            if int(rec.year) != int(best_match.year):
                issues.append(f"Year mismatch: cited {rec.year}, registry records {best_match.year}.")

        if not _first_author_matches(rec.first_author_surname, best_match, rec.raw):
            reg_first = best_match.authors[0] if best_match.authors else best_match.first_author_family
            cited_label = rec.first_author_surname or rec.author or "unknown"
            issues.append(f"First-author mismatch: cited '{cited_label}', registry records '{reg_first}'.")

        status = "MISMATCH" if issues else "VERIFIED"
        return AuditResult(
            index=rec.index,
            cite_key=rec.cite_key,
            status=status,
            similarity=sim_pct,
            retracted=False,
            claimed=rec,
            matched=best_match,
            issues=issues,
            canonical_bibtex=build_canonical_bibtex(rec.cite_key, best_match),
        )

    # Hallucinated / fabricated or hijacked DOI
    if rec.doi and doi_resolved_match is not None and doi_title_sim < 0.55:
        issues.append(
            f"DOI hijack / fabricated title: DOI '{rec.doi}' actually resolves to '{doi_resolved_match.title}' ({doi_resolved_match.year}), and no work matching '{rec.title}' exists in CrossRef or OpenAlex."
        )
    elif rec.doi and doi_resolved_match is None:
        issues.append(
            f"Unresolvable DOI '{rec.doi}' and no matching title found in CrossRef or OpenAlex (likely AI-hallucinated citation)."
        )
    elif best_match is not None and best_sim >= 0.55:
        issues.append(
            f"Low title similarity ({sim_pct}%) against closest registry entry '{best_match.title}' — likely spliced or hallucinated title."
        )
    else:
        issues.append("No matching publication found in CrossRef or OpenAlex (likely AI-hallucinated citation).")

    return AuditResult(
        index=rec.index,
        cite_key=rec.cite_key,
        status="HALLUCINATED",
        similarity=sim_pct,
        retracted=False,
        claimed=rec,
        matched=best_match if best_sim >= 0.55 else doi_resolved_match,
        issues=issues,
        canonical_bibtex="",
    )


def audit_bibliography(
    records: List[CitationRecord],
    *,
    offline: bool = False,
    workers: int = 4,
    fetcher: Optional[JsonFetcher] = None,
    mailto: str = "",
) -> List[AuditResult]:
    if not records:
        return []

    shared_fetcher = None if offline else (fetcher or make_default_http_fetcher(mailto=mailto))
    max_workers = 1 if offline else max(1, min(workers, len(records), 8))

    results_by_index: Dict[int, AuditResult] = {}
    if max_workers == 1:
        for rec in records:
            results_by_index[rec.index] = audit_reference(rec, offline=offline, fetcher=shared_fetcher)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_to_idx = {
                pool.submit(audit_reference, rec, offline=offline, fetcher=shared_fetcher): rec.index
                for rec in records
            }
            for fut in concurrent.futures.as_completed(fut_to_idx):
                idx = fut_to_idx[fut]
                results_by_index[idx] = fut.result()

    ordered = [results_by_index[rec.index] for rec in records]

    # Detect duplicate citations across the bibliography
    seen_keys: Dict[str, int] = {}
    for res in ordered:
        dedup_token = (
            f"doi:{res.claimed.doi.lower()}"
            if res.claimed.doi
            else f"title:{normalize_for_match(res.claimed.title)}"
        )
        if len(dedup_token) > 10:
            if dedup_token in seen_keys:
                prev = seen_keys[dedup_token]
                res.issues.append(f"Duplicate citation: repeats entry #{prev}.")
                if res.status == "VERIFIED":
                    res.status = "MISMATCH"
                elif res.status == "OFFLINE_OK":
                    res.status = "OFFLINE_WARN"
            else:
                seen_keys[dedup_token] = res.index

    return ordered


def summarize_results(results: List[AuditResult], *, offline: bool = False) -> Dict[str, Any]:
    counts: Dict[str, int] = {
        "total": len(results),
        "verified": 0,
        "mismatch": 0,
        "retracted": 0,
        "hallucinated": 0,
        "offline_ok": 0,
        "offline_warn": 0,
        "offline_invalid": 0,
    }
    for r in results:
        key = r.status.lower()
        if key in counts:
            counts[key] += 1
    return {
        "mode": "offline" if offline else "online",
        **counts,
    }


def _result_to_dict(res: AuditResult) -> Dict[str, Any]:
    return {
        "index": res.index,
        "cite_key": res.cite_key,
        "status": res.status,
        "similarity": res.similarity,
        "retracted": res.retracted,
        "claimed": {
            "source_kind": res.claimed.source_kind,
            "title": res.claimed.title,
            "author": res.claimed.author,
            "first_author_surname": res.claimed.first_author_surname,
            "year": res.claimed.year,
            "doi": res.claimed.doi,
            "raw": res.claimed.raw,
        },
        "matched": dataclasses.asdict(res.matched) if res.matched else None,
        "issues": res.issues,
        "canonical_bibtex": res.canonical_bibtex,
    }


def format_audit_report(
    results: List[AuditResult],
    *,
    output_format: str = "table",
    offline: bool = False,
) -> str:
    summary = summarize_results(results, offline=offline)
    fmt = output_format.lower().strip()

    if fmt == "json":
        payload = {
            "tool": "citeaudit-cli",
            "version": "1.0.0",
            "summary": summary,
            "results": [_result_to_dict(r) for r in results],
        }
        return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    if fmt == "markdown":
        lines = [
            "# CiteAudit Bibliography Verification Report",
            "",
        ]
        if offline:
            lines.append(
                f"- **Mode**: Offline Syntax & DOI Pre-Check  \n"
                f"- **Summary**: **{summary['total']}** total · "
                f"**{summary['offline_ok']}** OK · "
                f"**{summary['offline_warn']}** warnings · "
                f"**{summary['offline_invalid']}** invalid"
            )
        else:
            lines.append(
                f"- **Mode**: Live CrossRef + OpenAlex Audit  \n"
                f"- **Summary**: **{summary['total']}** total · "
                f"**{summary['verified']}** verified · "
                f"**{summary['mismatch']}** metadata mismatches · "
                f"**{summary['retracted']}** retracted · "
                f"**{summary['hallucinated']}** hallucinated / not found"
            )
        lines.extend(
            [
                "",
                "| # | Status | Key | Sim% | Claimed Citation / DOI | Findings & Canonical Match |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for r in results:
            label = (r.claimed.title or r.claimed.doi or r.claimed.raw)[:80].replace("|", "\\|")
            if r.claimed.year and r.claimed.title:
                label = f"{label} ({r.claimed.year})"
            findings_parts: List[str] = []
            if r.issues:
                findings_parts.extend(r.issues)
            elif r.matched:
                findings_parts.append(
                    f"Matched via {r.matched.source}: {r.matched.title} ({r.matched.year})"
                    + (f" `DOI:{r.matched.doi}`" if r.matched.doi else "")
                )
            else:
                findings_parts.append("Syntax OK")
            findings_str = "<br>".join(p.replace("|", "\\|") for p in findings_parts)
            lines.append(
                f"| {r.index} | **{r.status}** | `{r.cite_key}` | {r.similarity:.1f}% | {label} | {findings_str} |"
            )

        canonical_blocks = [r.canonical_bibtex for r in results if r.canonical_bibtex]
        if canonical_blocks:
            lines.extend(
                [
                    "",
                    "<details>",
                    "<summary>Canonical Corrected BibTeX Entries</summary>",
                    "",
                    "```bibtex",
                    "\n\n".join(canonical_blocks),
                    "```",
                    "</details>",
                ]
            )
        lines.extend(
            [
                "",
                "---",
                "_Interactive browser auditor & zero-exfiltration HTML export: [https://iloara.com/citeaudit](https://iloara.com/citeaudit)_",
                "",
            ]
        )
        return "\n".join(lines)

    # Default: crisp terminal table
    header = f"{'#':<4} {'STATUS':<15} {'KEY':<18} {'SIM%':>6}  {'CITATION & FINDINGS'}"
    sep = "-" * 94
    out_lines = [sep, header, sep]

    for r in results:
        display_title = r.claimed.title or r.claimed.doi or r.claimed.raw
        if not r.claimed.title and r.matched and r.matched.title:
            display_title = f"{r.claimed.doi} -> {r.matched.title}"
        if len(display_title) > 64:
            display_title = display_title[:61] + "..."
        key_short = r.cite_key if len(r.cite_key) <= 17 else r.cite_key[:14] + "..."
        out_lines.append(
            f"{r.index:<4} {r.status:<15} {key_short:<18} {r.similarity:>5.1f}%  {display_title}"
        )
        if r.matched and r.status == "VERIFIED" and r.matched.doi:
            out_lines.append(f"{'':<46}  doi:{r.matched.doi} ({r.matched.year}, {r.matched.source})")
        for issue in r.issues:
            out_lines.append(f"{'':<46}  ! {issue}")

    out_lines.append(sep)
    if offline:
        out_lines.append(
            f"Summary (offline): {summary['total']} checked | "
            f"{summary['offline_ok']} OK | "
            f"{summary['offline_warn']} warnings | "
            f"{summary['offline_invalid']} invalid"
        )
    else:
        out_lines.append(
            f"Summary: {summary['total']} audited | "
            f"{summary['verified']} VERIFIED | "
            f"{summary['mismatch']} MISMATCH | "
            f"{summary['retracted']} RETRACTED | "
            f"{summary['hallucinated']} HALLUCINATED"
        )
    out_lines.append(sep)
    return "\n".join(out_lines) + "\n"
