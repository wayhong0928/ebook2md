"""
Looks up 中文圖書分類號 (New Classification Scheme for Chinese Libraries) by ISBN
in the National Central Library union catalogue (NBINet) and stores it as
`ncl_class` in the manifest and in the book card's frontmatter.

Source: the catalogue's public SRU interface. Its robots.txt asks for 10 seconds
between requests, so ISBNs are sent in batches and the delay is fixed.
Numbers are only ever copied from a catalogue record whose title matches the
book: an ISBN printed in a book can belong to another book it cites.

manifest `ncl_class`: list of numbers, most common first (libraries can disagree);
[] = looked up, nothing usable found; missing = never looked up (or no ISBN).
"""
import http.client
import json
import re
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

from logger import get_logger
from manifest import load_manifest, save_manifest

log = get_logger("ncl_class")

SRU_URL = "https://nbinet.alma.exlibrisgroup.com/view/sru/886NCL_NBINET"
DELAY_SECONDS = 10
BATCH_SIZE = 12
PAGE_SIZE = 50

_MARC = "{http://www.loc.gov/MARC21/slim}"
_SRW = "{http://www.loc.gov/zing/srw/}"
_ISBN13 = re.compile(r"(?<!\d)97[89](?:[-\s–‐]?\d){10}(?!\d)")
_CLASS_NUMBER = re.compile(r"\d{3}(?:\.\d+)?")


# a frontmatter key with its value, also when the value is a block list
_KEY = r"(?m)^{}:.*\n(?:[ \t]+.*\n|-[ \t].*\n)*"


class LookupFailed(Exception):
    """The server answered, but not with a complete result list."""


def _valid_isbn13(isbn: str) -> bool:
    return len(isbn) == 13 and sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(isbn)) % 10 == 0


def find_isbns(text: str) -> list[str]:
    found = (re.sub(r"\D", "", m) for m in _ISBN13.findall(text))
    return [i for i in dict.fromkeys(found) if _valid_isbn13(i)]


def _opf_identifiers(epub_path: str) -> str:
    try:
        with zipfile.ZipFile(epub_path) as z:
            opf = next(n for n in z.namelist() if n.lower().endswith(".opf"))
            xml = z.read(opf).decode("utf-8", "replace")
    except (OSError, StopIteration, zipfile.BadZipFile):
        return ""
    return " ".join(re.findall(r"<dc:(?:identifier|source)[^>]*>([^<]*)<", xml))


def book_isbns(entry: dict) -> list[str]:
    """ISBNs of the book: EPUB metadata, then the first and last three in the text
    (the copyright page is at either end; the middle is mostly cited books)."""
    isbns = find_isbns(_opf_identifiers(entry["epub_path"])) if entry.get("epub_path") else []
    if entry.get("md_path"):
        try:
            in_text = find_isbns(Path(entry["md_path"]).read_text(encoding="utf-8"))
        except OSError:
            in_text = []
        isbns += in_text[:3] + in_text[-3:]
    return list(dict.fromkeys(isbns))


_EDITION = re.compile(r"[（(][^（()）]{1,8}版[）)]")  # （二版）、（全新修訂版）


def _norm(s: str) -> str:
    s = _EDITION.sub("", unicodedata.normalize("NFKC", s))
    s = re.sub(r"(?<!\d)(?<!\d[.,:])0+(?=\d)", "", s)  # volume '04' is '4' in the catalogue; not 1,000 or 3.05
    return re.sub(r"[\W_]+", "", s).lower().replace("臺", "台")


def titles_match(book_title: str, record_title: str) -> bool:
    """Same book, allowing for a missing subtitle or a small wording difference."""
    a, b = _norm(book_title), _norm(record_title)
    if not a or not b:
        return False
    if SequenceMatcher(None, a, b).ratio() >= 0.8:
        return True
    short, long_ = sorted((a, b), key=len)
    if len(short) >= 4:
        return short in long_
    # a title this short must be a whole part of the other one ('系列：書名')
    longer_raw = book_title if long_ == a else record_title
    return short in {_norm(p) for p in re.split(r"[:：/／=()（）\[\]【】《》_\s]+", longer_raw)}


def parse_records(xml: bytes) -> tuple[int, list[dict]]:
    """(total hits, [{"isbns", "title", "classes"}])."""
    root = ET.fromstring(xml)
    total = root.findtext(_SRW + "numberOfRecords")
    if total is None or root.find(_SRW + "diagnostics") is not None:
        raise LookupFailed("the answer is an error message: " + " ".join("".join(root.itertext()).split())[:200])
    records = []
    for rec in root.iter(_MARC + "record"):
        isbns, title, with_source, without = set(), "", [], []
        for field in rec.iter(_MARC + "datafield"):
            sub = {}
            for s in field.iter(_MARC + "subfield"):
                sub.setdefault(s.get("code"), (s.text or "").strip())
            tag = field.get("tag")
            if tag == "020":
                isbns.add(re.sub(r"[^\dX]", "", sub.get("a", "").split("(")[0]))
            elif tag == "245" and not title:
                title = " ".join(sub[c] for c in "anpb" if sub.get(c))
            elif tag == "084":
                number = sub.get("a", "").rstrip(".")
                if _CLASS_NUMBER.fullmatch(number):
                    if "ncsclt" in sub.get("2", ""):
                        with_source.append(number)
                    elif not sub.get("2"):
                        without.append(number)
        records.append({"isbns": isbns, "title": title, "classes": with_source or without})
    return int(total), records


def _fetch(isbns: list[str], start: int) -> bytes:
    query = urllib.parse.urlencode({
        "version": "1.2", "operation": "searchRetrieve", "recordSchema": "marcxml",
        "maximumRecords": PAGE_SIZE, "startRecord": start,
        "query": " or ".join(f'alma.isbn="{i}"' for i in isbns),
    })
    with urllib.request.urlopen(f"{SRU_URL}?{query}", timeout=60) as r:
        return r.read()


def matching_records(book_title: str, isbns: list[str], records: list[dict]) -> list[dict]:
    wanted = set(isbns)
    return [r for r in records if r["isbns"] & wanted and titles_match(book_title, r["title"])]


def choose_classes(book_title: str, isbns: list[str], records: list[dict]) -> list[str]:
    counts = Counter(c for r in matching_records(book_title, isbns, records) for c in dict.fromkeys(r["classes"]))
    return [c for c, _ in counts.most_common()]


def class_line(entry: dict) -> str:
    """Frontmatter line for a book card; '' when there is no number."""
    numbers = entry.get("ncl_class")
    return f"ncl_class: {json.dumps(numbers, ensure_ascii=False)}\n" if numbers else ""


def add_to_card(text: str, entry: dict) -> str:
    """Card text with its ncl_class line set from `entry` (removed when there is
    no number); nothing else changes."""
    line = class_line(entry)
    m = re.match(r"\ufeff?---\r?\n(.*?\n)---\r?\n", text, re.S)
    if not m:
        return text
    newline = "\r\n" if "\r\n" in m.group(0) else "\n"
    line = line.replace("\n", newline)
    front = re.sub(_KEY.format("ncl_class"), "", m.group(1))
    anchor = re.search(_KEY.format("sub_categories"), front) or re.search(_KEY.format("category"), front)
    at = anchor.end() if anchor else len(front)
    return text[:m.start(1)] + front[:at] + line + front[at:] + text[m.end(1):]


def update_classes(book_id: str | None = None, recheck: bool = False, dry_run: bool = False,
                   fetch=_fetch, delay: float = DELAY_SECONDS) -> dict[str, list[str]]:
    books = load_manifest()["books"]
    if book_id and book_id not in books:
        print(f"book_id not in manifest: {book_id}")
        return {}
    todo, no_isbn = {}, 0
    for bid in ([book_id] if book_id else books):
        if "ncl_class" in books[bid] and not recheck:
            continue
        isbns = book_isbns(books[bid])
        if isbns:
            todo[bid] = isbns
        else:
            no_isbn += 1
    queue = list(dict.fromkeys(i for isbns in todo.values() for i in isbns))
    print(f"{len(todo)} book(s) to look up, {len(queue)} ISBN(s); {no_isbn} without an ISBN")

    records, failed, first = [], set(), True
    for k in range(0, len(queue), BATCH_SIZE):
        batch, start = queue[k:k + BATCH_SIZE], 1
        while True:
            if not first:
                time.sleep(delay)
            first = False
            try:
                total, found = parse_records(fetch(batch, start))
                if not found and start <= total:
                    raise LookupFailed(f"got {start - 1} of {total} records")
            except (OSError, http.client.HTTPException, ET.ParseError, ValueError, LookupFailed) as e:
                log.error("NBINet lookup failed: %s", e)
                failed.update(batch)
                break
            records += found
            start += len(found)
            if start > total:
                break
        print(f"  {min(k + BATCH_SIZE, len(queue))}/{len(queue)} ISBNs", flush=True)

    result = {}
    for bid, isbns in todo.items():
        if failed & set(isbns):
            continue  # not recorded, so the next run asks again
        title = (books[bid].get("classification") or {}).get("title") or bid
        result[bid] = choose_classes(title, isbns, records)
        if dry_run and result[bid]:
            used = dict.fromkeys(r["title"] for r in matching_records(title, isbns, records) if r["classes"])
            print(f"  {bid} | {' ; '.join(used)} | {', '.join(result[bid])}")
    hits = sum(bool(v) for v in result.values())
    print(f"{hits} with a class number, {len(result) - hits} without, {len(todo) - len(result)} not looked up (request failed)")
    if dry_run:
        return result

    manifest = load_manifest()  # re-read: the lookup takes minutes
    entries = {bid: manifest["books"][bid] for bid in result if bid in manifest["books"]}
    for bid, entry in entries.items():
        entry["ncl_class"] = result[bid]
    save_manifest(manifest)
    cards = 0
    for bid, entry in entries.items():
        card = Path(entry["obsidian_card"]) if entry.get("obsidian_card") else None
        if not card or not card.exists():
            continue
        try:
            old = card.read_bytes().decode("utf-8")
            new = add_to_card(old, entry)
            if new != old:
                card.write_bytes(new.encode("utf-8"))
                cards += 1
        except (OSError, UnicodeDecodeError) as e:
            log.error("card not updated: %s: %s", card, e)
            print(f"  [warn] card not updated: {bid}")
    log.info("ncl_class: %d looked up, %d with a number, %d card(s) updated", len(result), hits, cards)
    print(f"{cards} card(s) updated")
    return result
