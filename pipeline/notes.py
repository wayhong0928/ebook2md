"""
Phase 2: Chapter-by-chapter book note generation.

Workflow:
  1. prepare_notes(book_id) → writes pending_notes.json with chapter content
     (uses EPUB directly for accurate chapter structure; MD is fallback)
  2. Claude Code reads pending_notes.json, generates notes_results.json
  3. apply_notes() → fills 10_Books/ note, creates 20_Concepts/ concept cards
"""
import json
import re
from datetime import date
from pathlib import Path

from config import PIPELINE_DIR, VAULT_ROOT
from logger import get_logger
from activity import record_book_action
from manifest import load_manifest, update_book
from ncl_class import class_line
from ebook2md.slicing import slice_epub, slice_md, print_report
from concept_match import card_sources

log = get_logger("notes")

PENDING_NOTES_FILE = PIPELINE_DIR / "pending_notes.json"
NOTES_RESULTS_FILE = PIPELINE_DIR / "notes_results.json"
def _safe_title(title: str) -> str:
    """Filename-safe concept title. Must be used for BOTH the card's filename
    and every wikilink that points at it — using the raw title for one and
    this for the other silently produces a broken link (e.g. "TCP/IP..." ->
    file "TCPIP....md" but link text still "[[TCP/IP...]]")."""
    return re.sub(r'[\\/:*?"<>|]', "", title)


# ---------------------------------------------------------------------------
# prepare_notes
# ---------------------------------------------------------------------------

def prepare_notes(book_id: str, max_chapters: int | None = None, tag: str | None = None) -> Path | None:
    """tag: optional namespace so multiple books can run prepare-notes/split-notes/
    merge-notes in parallel without overwriting each other's fixed-name files
    (pending_notes.json etc). Omit for the original single-book behavior."""
    manifest = load_manifest()
    entry = manifest["books"].get(book_id)
    if not entry:
        log.error("book_id not found: %s", book_id)
        return None

    classification = entry.get("classification", {})
    md_path = Path(entry["md_path"]) if entry.get("md_path") else None
    epub_path = Path(entry["epub_path"]) if entry.get("epub_path") else None

    chapters, report, source_used = [], {}, "epub"

    # EPUB first: accurate chapter structure from spine + TOC
    if epub_path and epub_path.exists() and epub_path.suffix.lower() == ".epub":
        chapters, report = slice_epub(epub_path)
        log.info("Sliced %d chapters from EPUB: %s", len(chapters), epub_path.name)

    # Fall back to MD if EPUB yields too few chapters
    if len(chapters) < 2 and md_path and md_path.exists():
        log.info("EPUB yielded %d chapter(s) — falling back to MD", len(chapters))
        chapters, report = slice_md(md_path.read_text(encoding="utf-8", errors="ignore"))
        source_used = "md"

    if not chapters:
        log.error("No chapters found for: %s", book_id)
        return None
    if not report.get("self_check", False):
        log.error("Slice self-check failed for %s: chapters don't re-join to the source text; not writing", book_id)
        return None

    if max_chapters:
        chapters = chapters[:max_chapters]

    payload = {
        "book_id": book_id,
        "title": classification.get("title") or book_id,
        "author": classification.get("author") or entry.get("author", ""),
        "category": classification.get("category") or entry.get("category", ""),
        "core_premise": classification.get("core_premise", ""),
        "total_chapters": len(chapters),
        "source_used": source_used,
        # back matter (notes, bibliography, index) is not summarised; titles
        # and sizes only, so the batches stay small
        "back_matter": report.get("back_matter", []),
        "slice_report": {k: v for k, v in report.items() if k != "back_matter"},
        "chapters": chapters,
    }

    out_path = PIPELINE_DIR / f"pending_notes_{tag}.json" if tag else PENDING_NOTES_FILE
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    record_book_action("notes_prepared", book_id, {
        "chapters": len(chapters), "source": source_used,
        "back_matter": len(report.get("back_matter", [])),
        "oversize_chapters": report.get("oversize_chapters", 0),
    })

    print(f"\nReady: {out_path}")
    print(f"  {len(chapters)} chapters ({source_used})")
    print_report(report, chapters)
    print("\nAsk Claude Code:")
    print(f'  "請讀 {out_path.relative_to(PIPELINE_DIR.parent)}，幫我生成書籍筆記，輸出到 pipeline/notes_results{"_" + tag if tag else ""}.json"')
    return out_path


# ---------------------------------------------------------------------------
# split_pending_notes / merge_notes_results — for books too large for one
# subagent context window. prepare_notes() no longer truncates chapters by
# default (whole book, every chapter); when the raw content is large, split
# into batches here, hand each batch to its own subagent, then merge their
# partial notes_results back into one file before apply_notes().
# ---------------------------------------------------------------------------

DEFAULT_MAX_CHARS_PER_BATCH = 150_000


def split_pending_notes(
    pending_path: Path | None = None,
    max_chars_per_batch: int = DEFAULT_MAX_CHARS_PER_BATCH,
    tag: str | None = None,
) -> list[Path]:
    """
    Split a prepared pending_notes.json into N batch files
    (pending_notes_batch1.json, batch2.json, ... or, with tag, the
    pending_notes_{tag}_batch{N}.json equivalents) if its total content
    exceeds max_chars_per_batch. Each batch keeps chapters contiguous
    (never splits a chapter across batches) and carries the same book-level
    metadata plus batch_num/total_batches for traceability.

    tag: same namespacing as prepare_notes()'s tag — lets multiple books run
    split-notes/merge-notes in parallel without clobbering each other's
    fixed-name batch files. Omit for the original single-book behavior.

    Returns the list of batch file paths (length 1 if no split was needed —
    the single path is still the (possibly tagged) pending_notes file itself,
    unchanged).
    """
    if pending_path is None:
        pending_path = (PIPELINE_DIR / f"pending_notes_{tag}.json") if tag else PENDING_NOTES_FILE
    data = json.loads(pending_path.read_text(encoding="utf-8"))
    chapters = data["chapters"]
    total_chars = sum(c["char_count"] for c in chapters)

    if total_chars <= max_chars_per_batch:
        return [pending_path]

    batches: list[list[dict]] = []
    cur: list[dict] = []
    cur_chars = 0
    for ch in chapters:
        n = ch["char_count"]
        # an oversized single chapter gets its own batch rather than blocking others
        if cur and cur_chars + n > max_chars_per_batch:
            batches.append(cur)
            cur, cur_chars = [], 0
        cur.append(ch)
        cur_chars += n
    if cur:
        batches.append(cur)

    paths = []
    for i, batch_chapters in enumerate(batches, 1):
        batch_payload = {
            **{k: v for k, v in data.items() if k not in ("chapters", "back_matter", "slice_report")},
            "batch_num": i,
            "total_batches": len(batches),
            "chapters": batch_chapters,
        }
        suffix = f"_{tag}_batch{i}" if tag else f"_batch{i}"
        batch_path = PIPELINE_DIR / f"pending_notes{suffix}.json"
        batch_path.write_text(
            json.dumps(batch_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        paths.append(batch_path)

    log.info(
        "Split pending_notes into %d batch(es) (total %d chars, budget %d/batch)",
        len(batches), total_chars, max_chars_per_batch,
    )
    print(f"\nSplit into {len(batches)} batch(es):")
    for i, p in enumerate(paths, 1):
        n_ch = len(batches[i - 1])
        n_chars = sum(c["char_count"] for c in batches[i - 1])
        print(f"  {p.name}: {n_ch} chapters, {n_chars} chars")
    result_suffix = f"_{tag}_batch" if tag else "_batch"
    print("\nAsk Claude Code to generate each batch (parallel subagents OK, cap ~3 at once),")
    print(f'each writing to notes_results{result_suffix}{{N}}.json, then run:')
    tag_flag = f' --tag "{tag}"' if tag else ""
    print(f'  python pipeline/run_pipeline.py merge-notes --book-id "<id>" --batches {len(batches)}{tag_flag}')
    return paths


def merge_notes_results(book_id: str, num_batches: int, tag: str | None = None) -> Path:
    """
    Merge notes_results_batch1.json..batchN.json (or, with tag, the
    notes_results_{tag}_batch{N}.json equivalents — each in the same
    {book_id, book_summary, chapters, concept_cards} shape as a normal
    notes_results.json) into a single merged file ready for apply_notes().
    Chapters are concatenated and sorted by chapter_num. Concept cards are
    deduped by title (first occurrence wins — later batches redefining the
    same concept are dropped, not overwritten, since parallel subagents
    can't see each other's output while working).

    tag: same namespacing as prepare_notes()/split_pending_notes() — reads
    the tagged batch files and writes notes_results_{tag}.json instead of
    the fixed NOTES_RESULTS_FILE, so parallel books don't collide. Pass the
    returned path to `apply-notes --input <path>`. Omit tag for the original
    single-book behavior (writes NOTES_RESULTS_FILE, as before).
    """
    all_chapters: list[dict] = []
    all_cards: list[dict] = []
    seen_titles: set[str] = set()
    summaries: list[str] = []
    dropped_duplicate_cards = 0

    batch_suffix = f"_{tag}_batch" if tag else "_batch"
    for i in range(1, num_batches + 1):
        batch_result_path = PIPELINE_DIR / f"notes_results{batch_suffix}{i}.json"
        if not batch_result_path.exists():
            raise FileNotFoundError(f"Missing batch result: {batch_result_path}")
        d = json.loads(batch_result_path.read_text(encoding="utf-8"))
        all_chapters.extend(d.get("chapters", []))
        if d.get("book_summary"):
            summaries.append(d["book_summary"])
        for c in d.get("concept_cards", []):
            if c["title"] in seen_titles:
                dropped_duplicate_cards += 1
                continue
            seen_titles.add(c["title"])
            all_cards.append(c)

    all_chapters.sort(key=lambda c: c["chapter_num"])
    merged = {
        "book_id": book_id,
        # if no single batch wrote a whole-book summary, concatenate the
        # per-batch summaries as a stand-in; a human/Claude can tighten it later
        "book_summary": summaries[0] if len(summaries) == 1 else " ".join(summaries),
        "chapters": all_chapters,
        "concept_cards": all_cards,
    }
    out_path = (PIPELINE_DIR / f"notes_results_{tag}.json") if tag else NOTES_RESULTS_FILE
    out_path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log.info(
        "Merged %d batch(es) for %s: %d chapters, %d concept cards (%d duplicate titles dropped)",
        num_batches, book_id, len(all_chapters), len(all_cards), dropped_duplicate_cards,
    )
    print(f"\nMerged {num_batches} batch(es) -> {out_path}")
    print(f"  {len(all_chapters)} chapters, {len(all_cards)} concept cards ({dropped_duplicate_cards} duplicate titles dropped)")
    if tag:
        print(f'  Apply with: python pipeline/run_pipeline.py apply-notes --input "{out_path}"')
    return out_path


# ---------------------------------------------------------------------------
# apply_notes
# ---------------------------------------------------------------------------

def apply_notes(results_path: Path = NOTES_RESULTS_FILE) -> bool:
    if not results_path.exists():
        log.error("Notes results not found: %s", results_path)
        return False

    try:
        data = json.loads(results_path.read_text(encoding="utf-8"))
    except Exception as e:
        log.error("Cannot parse notes results: %s", e)
        return False

    book_id = data.get("book_id")
    manifest = load_manifest()
    entry = manifest["books"].get(book_id)
    if not entry:
        log.error("book_id not in manifest: %s", book_id)
        return False

    classification = entry.get("classification", {})
    chapters_data = data.get("chapters", [])
    concepts_dir = VAULT_ROOT / "20_Concepts"
    concepts_dir.mkdir(exist_ok=True)

    # Concepts that will actually have a card (this run's new cards, plus any
    # already existing from prior books) — used to avoid wikilinking chapter
    # key_concepts that were never turned into a card (a recurring source of
    # broken links, since key_concepts often includes people/places that this
    # pipeline deliberately doesn't card).
    new_card_titles = {_safe_title(c["title"]) for c in data.get("concept_cards", [])}
    known_concepts = new_card_titles | {p.stem for p in concepts_dir.glob("*.md")}

    # Re-apply guard: if this book already went through Phase 2 before (status
    # already notes_generated), a prior run may have left concept cards behind
    # that this run's notes_results.json no longer produces — e.g. an earlier
    # partial/truncated run (old chapter cap, batch failure) generated cards
    # under slightly different titles that a later full run doesn't repeat.
    # apply_notes() only ever creates/overwrites cards, it never deletes, so
    # these silently pile up as orphaned near-duplicates (see 2026-08 vault
    # audit: 9 books double-applied, 44 concept cards for one book alone).
    # We don't auto-delete — a human may have hand-edited an old card — but we
    # surface the list loudly, both on stdout and in the activity log, so the
    # gap is visible the moment it's created instead of months later.
    if entry.get("status") == "notes_generated":
        book_title_guess = classification.get("title") or book_id
        existing_for_book = []
        for p in concepts_dir.glob("*.md"):
            try:
                text = p.read_text(encoding="utf-8")
            except OSError:
                continue
            if book_title_guess in card_sources(text):
                existing_for_book.append(p.stem)
        stale = sorted(set(existing_for_book) - new_card_titles)
        if stale:
            print(f"  [warn]     re-applying to a book already marked notes_generated;")
            print(f"             {len(stale)} existing concept card(s) are NOT in this run's output")
            print(f"             (may be orphans from a prior partial/duplicate run — review manually):")
            for t in stale:
                print(f"               - {t}")
            record_book_action("stale_concepts_on_reapply", book_id, {"titles": stale})

    # 1. Update 書籍筆記 in 10_Books/ (create if deleted or missing)
    if entry.get("obsidian_card"):
        card_path = Path(entry["obsidian_card"])
        card_path.parent.mkdir(parents=True, exist_ok=True)
        card_path.write_text(
            _render_book_notes(entry, classification, chapters_data, data.get("book_summary", ""), known_concepts),
            encoding="utf-8",
        )
        action = "Created" if not card_path.exists() else "Updated"
        print(f"  [notes]    {action}: {card_path.name}")

    # 2. Concept cards in 20_Concepts/ (no separate book card)
    # Use the book note's actual filename (not book_id) for the source_book
    # wikilink target — book_id can diverge from the real book_id when the
    # original filename contained spaces that got normalised in the manifest key.
    book_title = card_path.stem if entry.get("obsidian_card") else book_id
    created = 0
    shared = []
    for c in data.get("concept_cards", []):
        safe_title = _safe_title(c["title"])
        cc_path = concepts_dir / f"{safe_title}.md"
        if not cc_path.exists():
            cc_path.write_text(_render_concept_card(c, book_title, known_concepts), encoding="utf-8")
            created += 1
        elif _add_source_to_card(cc_path, c, book_title, known_concepts):
            shared.append(safe_title)
    if created:
        print(f"  [concepts]  {created} concept card(s) created")
    if shared:
        print(f"  [concepts]  {len(shared)} card(s) shared with other books updated: "
              + "、".join(shared))

    # 3. Manifest update
    update_book(book_id, {"status": "notes_generated"})
    record_book_action("notes_applied", book_id, {
        "chapters": len(chapters_data), "concepts": created, "shared_concepts": shared,
    })
    print(f"  [ok] {book_id}: notes_generated")
    return True


_CJK = re.compile(r"[⺀-〿぀-ヿ㐀-䶿一-鿿豈-﫿︰-﹏＀-￯]")


def _quote_block(quote: str) -> str:
    """A quote as one `> ` line. Hard line breaks copied from the book are
    joined: directly when both sides are CJK characters or full-width
    punctuation, with one space otherwise. Blank lines are dropped."""
    out = ""
    for line in (l.strip() for l in quote.split("\n")):
        if not line:
            continue
        if out and not (_CJK.match(out[-1]) and _CJK.match(line[0])):
            out += " "
        out += line
    return f"> {out}"


_TAGGED = re.compile(r"（\[\[([^\]]+)\]\]）\s*$")


def _section(text: str, name: str):
    return re.search(rf"(\n## {name}\n)(.*?)(?=\n## |\Z)", text, re.S)


def _put_book_block(text: str, name: str, book: str, first: str, new_block: str) -> str:
    """In section `name` of a shared card (blocks separated by blank lines,
    each ending with （[[book]]）), replace `book`'s block with `new_block`,
    dropping any second block of that book, or append it. An untagged first
    block belongs to `first` (the card's first source) and gets tagged once
    the section holds another book's block."""
    m = _section(text, name)
    if not m:
        return text
    blocks = [b.strip("\n") for b in re.split(r"\n[ \t]*\n", m.group(2).strip("\n")) if b.strip()]
    owners = [(_TAGGED.search(b).group(1) if _TAGGED.search(b) else (first if i == 0 else None))
              for i, b in enumerate(blocks)]
    if book in owners:
        idx = owners.index(book)
        blocks[idx] = new_block
        blocks = [b for i, b in enumerate(blocks) if i == idx or owners[i] != book]
    else:
        blocks.append(new_block)
    if len(blocks) > 1 and not _TAGGED.search(blocks[0]) and first and first != book:
        blocks[0] += f"（[[{first}]]）" if name == "定義" else f"\n（[[{first}]]）"
    return text[:m.start(2)] + "\n\n".join(blocks) + "\n" + text[m.end(2):]


def _add_source_to_card(path: Path, concept: dict, book_title: str,
                        known_concepts: set[str] | None = None) -> bool:
    """A card with this title already exists, from another book: add this
    book to source_book, put its definition under 定義 and its quote under
    原文 (each tagged with the book), and add any new related concepts. When
    the card already lists this book (the book is being re-run), its earlier
    definition and quote are replaced, not added again. A card whose only
    source is this book is left alone. Returns True when the card changed."""
    text = before = path.read_text(encoding="utf-8")
    sources = card_sources(text)
    if book_title not in sources:
        sources.append(book_title)
        block = "source_book:\n" + "".join(f'  - "[[{b}]]"\n' for b in sources)
        text, n = re.subn(r'^source_book:\s*"\[\[.*?\]\]"[ \t]*\n', lambda m: block, text, count=1, flags=re.M)
        if not n:
            text, n = re.subn(r'^source_book:[ \t]*\n(?:[ \t]+-[ \t]*"\[\[.*?\]\]"[ \t]*\n)+', lambda m: block,
                              text, count=1, flags=re.M)
        if not n:  # no source_book at all: add it before the closing ---
            text = re.sub(r"\A(---\n.*?\n)(---\n)", lambda m: m.group(1) + block + m.group(2),
                          text, count=1, flags=re.S)
    if len(sources) < 2:
        return False

    definition = concept.get("definition", "").strip()
    if definition:
        text = _put_book_block(text, "定義", book_title, sources[0], f"{definition}（[[{book_title}]]）")
    quote = concept.get("source_quote", "").strip()
    if quote:
        quote_block = _quote_block(quote)
        text = _put_book_block(text, "原文", book_title, sources[0], f"{quote_block}\n（[[{book_title}]]）")

    existing_links = set(re.findall(r"\[\[(.*?)\]\]", text))
    new_related = []
    for r in concept.get("related_concepts", []):
        safe = _safe_title(r)
        # only names that have a card: a plain-text name on another book's card is clutter
        if safe in existing_links or safe == path.stem or (known_concepts is not None and safe not in known_concepts):
            continue
        if f"- [[{safe}]]" not in new_related:
            new_related.append(f"- [[{safe}]]")
    if new_related:
        def _extend(m):
            body = m.group(2).rstrip("\n")
            if body.strip() == "*（無）*":
                body = ""
            body = (body + "\n" if body else "") + "\n".join(new_related)
            return m.group(1) + body + "\n" + m.group(3)
        text = re.sub(r"(## 相關概念\n)(.*?)(\n## )", _extend, text, count=1, flags=re.S)

    if text == before:
        return False
    path.write_text(text, encoding="utf-8")
    return True


# ---------------------------------------------------------------------------
# stale_review — companion to apply_notes()'s stale-concept-card warning.
# Ranks each pre-existing "orphan" card (title not in this run's output)
# against every card this run *did* produce, by textual similarity of both
# definition and source_quote. Exact-title matching alone misses reworded
# duplicates (see CLAUDE.md 孤兒卡review lesson, 2026-08-09) — this makes that
# comparison a reusable command instead of a hand-rolled script each time.
# Read-only: never edits or deletes any file. Merge/redirect decisions stay
# with a human (or Claude) reading the actual card content, not this script.
# ---------------------------------------------------------------------------

def stale_review(book_id: str, results_path: Path = NOTES_RESULTS_FILE, top_n: int = 3) -> list[dict]:
    from difflib import SequenceMatcher

    manifest = load_manifest()
    entry = manifest["books"].get(book_id, {})
    classification = entry.get("classification", {})
    book_title_guess = classification.get("title") or book_id

    data = json.loads(results_path.read_text(encoding="utf-8"))
    new_cards = {
        _safe_title(c["title"]): (c.get("definition", ""), c.get("source_quote", ""))
        for c in data.get("concept_cards", [])
    }

    concepts_dir = VAULT_ROOT / "20_Concepts"
    def_pat = re.compile(r'## 定義\s*\n(.*?)(?=\n##|\Z)', re.S)
    quote_pat = re.compile(r'## 原文\s*\n>\s*(.*?)(?=\n##|\Z)', re.S)

    results = []
    for p in concepts_dir.glob("*.md"):
        if p.stem in new_cards:
            continue  # this run itself (re)wrote it — not a stale candidate
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        if book_title_guess not in card_sources(text):
            continue

        dm, qm = def_pat.search(text), quote_pat.search(text)
        old_def = dm.group(1).strip() if dm else ""
        old_quote = qm.group(1).strip() if qm else ""

        scored = []
        for nt, (ndef, nquote) in new_cards.items():
            r_def = SequenceMatcher(None, old_def, ndef).ratio()
            r_quote = SequenceMatcher(None, old_quote, nquote).ratio() if old_quote and nquote else 0.0
            scored.append({"score": max(r_def, r_quote), "def_score": r_def, "quote_score": r_quote,
                           "candidate_title": nt, "candidate_definition": ndef})
        scored.sort(key=lambda s: s["score"], reverse=True)

        results.append({
            "stale_title": p.stem,
            "stale_definition": old_def,
            "top_candidates": scored[:top_n],
        })

    results.sort(key=lambda r: r["top_candidates"][0]["score"] if r["top_candidates"] else 0, reverse=True)
    return results


def print_stale_review(book_id: str, results_path: Path = NOTES_RESULTS_FILE) -> None:
    rows = stale_review(book_id, results_path)
    if not rows:
        print(f"\n沒有找到《{book_id}》的孤兒卡候選（可能這本書不是重跑，或這次輸出涵蓋了全部既有標題）。")
        return
    print(f"\n=== 孤兒卡review候選：{book_id}（{len(rows)}張既有卡不在這次輸出中）===")
    print("依最高相似度分數排序，分數高不代表一定是重複，仍需人工讀原文確認再決定合併／保留。\n")
    for r in rows:
        print(f"[舊卡] {r['stale_title']}")
        print(f"  定義: {r['stale_definition'][:80]}")
        for c in r["top_candidates"]:
            print(f"    候選[def={c['def_score']:.2f} quote={c['quote_score']:.2f}] "
                  f"{c['candidate_title']}: {c['candidate_definition'][:60]}")
        print()


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

def _render_book_notes(entry: dict, classification: dict, chapters: list[dict], book_summary: str, known_concepts: set[str] | None = None) -> str:
    # PDF 書的 manifest 是 epub_path: None，書名改從 md／pdf 路徑取
    source_path = entry.get("epub_path") or entry.get("md_path") or entry.get("pdf_path") or ""
    title = classification.get("title") or Path(source_path).stem
    author = classification.get("author") or entry.get("author", "")
    category = classification.get("category") or entry.get("category", "")
    sub_cat_yaml = json.dumps(classification.get("sub_categories", []), ensure_ascii=False)
    series = classification.get("series", "")
    volume = classification.get("volume")
    core_premise = classification.get("core_premise", "")
    tags = ["#type/book"] + classification.get("tags", [])
    tags_yaml = "\n".join(f'  - "{t}"' for t in tags)
    today = date.today().isoformat()

    series_line = f'series: "{series}"\n' if series else ""
    volume_line = f"volume: {volume}\n" if volume is not None else ""

    # Use Phase 2 book_summary as primary; fall back to Phase 1 toc_summary
    summary_text = book_summary or classification.get("toc_summary", "")

    # Only concepts that actually have (or will have) a card get wikilinked;
    # everything else renders as plain text so it can't become a broken link.
    def _link_or_plain(name: str) -> str:
        safe = _safe_title(name)
        return f"[[{safe}]]" if known_concepts is None or safe in known_concepts else name

    chapter_sections = []
    seen_concepts: set[str] = set()
    all_concepts: list[str] = []
    for ch in chapters:
        quotes_raw = ch.get("key_quotes", [])
        quotes = "\n".join(_quote_block(q) for q in quotes_raw)
        concepts_raw = ch.get("key_concepts", [])
        concepts = "\n".join(f"- {_link_or_plain(c)}" for c in concepts_raw)
        chapter_sections.append(
            f"### {ch['title']}\n\n"
            f"#### 摘要\n{ch.get('summary', '')}\n\n"
            f"#### 重點擷取\n{quotes if quotes else '*（無）*'}\n\n"
            f"#### 關鍵概念\n{concepts if concepts else '*（無）*'}\n\n"
            f"#### 我的想法\n\n\n---"
        )
        for c in concepts_raw:
            if c not in seen_concepts:
                all_concepts.append(c)
                seen_concepts.add(c)

    source_pdf_line = f'source_pdf: "{entry["pdf_path"]}"\n' if entry.get("pdf_path") else ""
    concepts_links = "\n".join(f"- {_link_or_plain(c)}" for c in all_concepts) or "*（無）*"
    linkable_concepts = [_safe_title(c) for c in all_concepts if known_concepts is None or _safe_title(c) in known_concepts]

    return (
        f"---\n"
        f'title: "{title}"\n'
        f'author: "{author}"\n'
        f'category: "{category}"\n'
        f"sub_categories: {sub_cat_yaml}\n"
        f"{class_line(entry)}"
        f"{series_line}"
        f"{volume_line}"
        f"tags:\n{tags_yaml}\n"
        f'core_premise: "{core_premise}"\n'
        f'source_epub: "{entry.get("epub_path") or ""}"\n'
        f"{source_pdf_line}"
        f'source_md: "{entry.get("md_path") or ""}"\n'
        f'date_added: "{today}"\n'
        f'status: "notes_generated"\n'
        f"---\n\n"
        f"## 核心前提\n{core_premise}\n\n"
        f"## 目錄摘要\n{summary_text}\n\n"
        f"---\n\n"
        f"## 章節筆記\n\n"
        + "\n\n".join(chapter_sections)
        + f"\n\n## 全書概念連結\n{concepts_links}\n\n"
        + f"## MOC 連結建議\n- 可加入：[[_{category}_MOC]]\n- 相關概念：{'、'.join(f'[[{c}]]' for c in linkable_concepts[:5]) or '*（無）*'}\n\n"
        + "## 整體心得\n"
    )


def _render_concept_card(concept: dict, book_id: str, known_concepts: set[str] | None = None) -> str:
    title = concept.get("title", "")
    definition = concept.get("definition", "")
    source_quote = concept.get("source_quote", "")
    quote_block = _quote_block(source_quote)
    related_raw = concept.get("related_concepts", [])
    related = "\n".join(
        f"- [[{_safe_title(r)}]]" if known_concepts is None or _safe_title(r) in known_concepts else f"- {r}"
        for r in related_raw
    )
    today = date.today().isoformat()

    return (
        f"---\n"
        f'title: "{title}"\n'
        f"tags:\n"
        f'  - "#type/concept"\n'
        f'source_book: "[[{book_id}]]"\n'
        f'date_added: "{today}"\n'
        f"---\n\n"
        f"## 定義\n{definition}\n\n"
        f"## 原文\n{quote_block}\n\n"
        f"## 相關概念\n{related or '*（無）*'}\n\n"
        f"## 我的理解\n"
    )
