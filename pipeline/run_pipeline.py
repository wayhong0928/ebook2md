"""
Main CLI entry point for the epub → Obsidian classification pipeline.

Workflow (no API key required):
  1. python run_pipeline.py scan
  2. python run_pipeline.py convert --all
  3. python run_pipeline.py prepare-batch --limit 20
     → ask Claude Code: "請分類 pipeline/pending_classify.json，輸出到 pipeline/classify_results.json"
  4. python run_pipeline.py apply-batch
  5. python run_pipeline.py reclassify --book-id "<id>"   (if needed)
  6. python run_pipeline.py inbox-move --book-id "<id>"   (approve inbox cards)

Other commands:
  python run_pipeline.py log           (show recent activity)
  python run_pipeline.py history --book-id "<id>"
"""
import argparse
import csv
import json
import shutil
import sys
from pathlib import Path

# Windows terminals often default to the cp950/cp936 codepage, which cannot
# encode rare CJK characters (e.g. "〇") that show up in some book titles.
# That previously crashed print()/log calls mid-command (see CLAUDE.md
# "書名／檔名含罕見中文字元...cp950 codepage 無法編碼而崩潰"). Force UTF-8
# on stdout/stderr so callers no longer need to remember a PYTHONIOENCODING
# prefix by hand.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

sys.path.insert(0, str(Path(__file__).parent))

from logger import get_logger
from activity import print_recent, book_history, record
from manifest import scan, load_manifest, get_books_needing_processing
from convert import convert_batch, convert_one
from classify import prepare_batch, apply_batch, RESULTS_FILE
from create_book_card import create_card, create_cards_batch
from sync import reclassify, move_from_inbox
from notes import prepare_notes, apply_notes, split_pending_notes, merge_notes_results, print_stale_review, NOTES_RESULTS_FILE
from onepage_candidates import generate_candidates

log = get_logger("pipeline")


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def cmd_scan(args):
    record("scan_started")
    manifest = scan(verbose=True)
    record("scan_complete", details={"total": len(manifest["books"])})


def cmd_convert(args):
    if args.book:
        epub_path = Path(args.book)
        if not epub_path.exists():
            log.error("File not found: %s", epub_path)
            sys.exit(1)
        md_path = convert_one(epub_path, force=args.force)
        if not md_path:
            sys.exit(1)
    elif args.all:
        manifest = scan(verbose=False)
        pending = get_books_needing_processing(manifest)
        if not pending:
            print("No books pending conversion. Run 'scan' first.")
            return
        convert_batch(book_ids=[b["id"] for b in pending], force=args.force)
    else:
        print("Error: specify --all or --book <path>", file=sys.stderr)
        sys.exit(1)


def cmd_prepare_batch(args):
    prepare_batch(limit=args.limit, force=args.force)


def cmd_apply_batch(args):
    results_path = Path(args.input) if args.input else RESULTS_FILE
    if not results_path.exists():
        log.error("Results file not found: %s", results_path)
        print(f"\nResults file not found: {results_path}")
        print("Ask Claude Code to classify pending_classify.json first.")
        sys.exit(1)

    classifications = apply_batch(results_path)
    if not classifications:
        print("No classifications applied.")
        return

    if args.cards:
        print(f"\n=== Creating Obsidian cards ===")
        create_cards_batch(classifications, dry_run=args.dry_run)
    else:
        print(f"\n{len(classifications)} classifications applied to manifest.")
        print("Run with --cards to also create Obsidian cards, or run 'create-cards' separately.")


def cmd_create_cards(args):
    manifest = load_manifest()
    if args.book_id:
        entry = manifest["books"].get(args.book_id)
        if not entry or not entry.get("classification"):
            log.error("No classification found for: %s", args.book_id)
            sys.exit(1)
        create_card(args.book_id, entry["classification"], dry_run=args.dry_run)
    else:
        classified = {
            k: v["classification"]
            for k, v in manifest["books"].items()
            if v.get("status") == "classified" and v.get("classification")
        }
        if not classified:
            print("No classified books without cards found.")
            return
        create_cards_batch(classified, dry_run=args.dry_run)


def cmd_reclassify(args):
    if not args.book_id:
        print("Error: --book-id required", file=sys.stderr)
        sys.exit(1)
    manifest = load_manifest()
    entry = manifest["books"].get(args.book_id, {})
    existing_classification = entry.get("classification")
    if existing_classification:
        existing_classification = dict(existing_classification)
        existing_classification["category"] = args.category
    if args.subfolder is not None or args.no_subfolder:
        existing_classification = existing_classification or {"category": args.category}
        existing_classification["subfolder_name"] = args.subfolder if args.subfolder is not None else ""
    reclassify(
        args.book_id,
        args.category,
        new_classification=existing_classification,
        dry_run=args.dry_run,
    )


def cmd_onepage_candidates(args):
    entry = load_manifest()["books"].get(args.book_id)
    if not entry:
        print(f"Book not found: {args.book_id}", file=sys.stderr)
        sys.exit(1)
    epub = Path(entry["epub_path"]) if entry.get("epub_path") else None
    if not epub or not epub.is_file():
        print(f"EPUB not found for: {args.book_id}", file=sys.stderr)
        sys.exit(1)
    note = None
    if entry.get("status") == "notes_generated" and entry.get("obsidian_card"):
        note = Path(entry["obsidian_card"])
        if not note.is_file():
            print(f"Obsidian note not found: {note}", file=sys.stderr)
            sys.exit(1)
    result = generate_candidates(epub, note)
    output = json.dumps(result, ensure_ascii=False, indent=1)
    if args.output:
        Path(args.output).write_text(output + "\n", encoding="utf-8")
        print(f"Wrote {len(result['candidates'])} candidates: {args.output}")
    else:
        print(output)


def cmd_notebook_stage(args):
    books = load_manifest()["books"]
    try:
        ids = [line.strip() for line in Path(args.books).read_text(encoding="utf-8").splitlines()
               if line.strip() and not line.lstrip().startswith("#")]
    except OSError as exc:
        print(f"Cannot read book list: {exc}", file=sys.stderr)
        sys.exit(1)

    out_dir = Path(args.out)
    csv_path = out_dir.parent / f"{out_dir.name}_對照表.csv"
    rows = []
    used_names = set()
    staged = 0
    for book_id in ids:
        entry = books.get(book_id)
        category = entry.get("category", "") if entry else ""
        source = None
        kind = ""
        if entry:
            for field, candidate_kind in (("md_path", "md"), ("pdf_path", "pdf")):
                value = entry.get(field)
                if value and Path(value).is_file():
                    source, kind = Path(value), candidate_kind
                    break
        if source is None:
            reason = "book_id 不在 manifest" if not entry else "md 與 pdf 路徑皆無可用檔案"
            print(f"[error] {book_id}: {reason}", file=sys.stderr)
            rows.append([book_id, category, "未放入", "", "", "", reason])
            continue

        name = source.name
        if name in used_names or (out_dir / name).exists():
            stem = source.stem
            number = 2
            while f"{stem}_{number}{source.suffix}" in used_names or (out_dir / f"{stem}_{number}{source.suffix}").exists():
                number += 1
            name = f"{stem}_{number}{source.suffix}"
        used_names.add(name)
        chars = len(source.read_text(encoding="utf-8")) if kind == "md" else ""
        note = "超過 50 萬字，需手動切分" if kind == "md" and chars > 500_000 else ""
        if note:
            print(f"[warning] {book_id}: {note}", file=sys.stderr)
        rows.append([book_id, category, name, str(source), f"{source.stat().st_size / 1024 / 1024:.2f}", chars, note])
        staged += 1
        print(f"{'[dry-run] would copy' if args.dry_run else 'copy'}: {source} -> {out_dir / name}")
        if not args.dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, out_dir / name)

    if staged > 50:
        print(f"[warning] {staged} files exceed NotebookLM's 50-source limit per notebook", file=sys.stderr)
    if args.dry_run:
        print(f"[dry-run] would write {csv_path} ({len(rows)} rows); no files created")
    else:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["書", "分類", "上傳檔", "來源路徑", "MB", "字數(md)", "說明"])
            writer.writerows(rows)
        print(f"Wrote comparison table: {csv_path}")


def cmd_inbox_move(args):
    if not args.book_id:
        print("Error: --book-id required", file=sys.stderr)
        sys.exit(1)
    move_from_inbox(args.book_id, dry_run=args.dry_run)


def cmd_prepare_notes(args):
    if not args.book_id:
        print("Error: --book-id required", file=sys.stderr)
        sys.exit(1)
    prepare_notes(args.book_id, max_chapters=args.max_chapters, tag=args.tag)


def cmd_apply_notes(args):
    from pathlib import Path
    results_path = Path(args.input) if args.input else NOTES_RESULTS_FILE
    if not results_path.exists():
        log.error("Notes results not found: %s", results_path)
        print(f"\nNotes results not found: {results_path}")
        print("Ask Claude Code to generate notes first.")
        sys.exit(1)
    apply_notes(results_path)


def cmd_split_notes(args):
    split_pending_notes(max_chars_per_batch=args.max_chars, tag=args.tag)


def cmd_merge_notes(args):
    if not args.book_id:
        print("Error: --book-id required", file=sys.stderr)
        sys.exit(1)
    merge_notes_results(args.book_id, args.batches, tag=args.tag)


def cmd_stale_review(args):
    from pathlib import Path
    results_path = Path(args.input) if args.input else NOTES_RESULTS_FILE
    if not results_path.exists():
        print(f"\nNotes results not found: {results_path}")
        sys.exit(1)
    print_stale_review(args.book_id, results_path)


def cmd_concept_match(args):
    import json
    from pathlib import Path
    from concept_match import match, queries_from_results, queries_from_book, print_matches

    def _book_title(book_id):
        # source_book links point at the book note's filename, which can
        # differ from the manifest key (see apply_notes)
        entry = load_manifest()["books"].get(book_id, {})
        if entry.get("obsidian_card"):
            return Path(entry["obsidian_card"]).stem
        return entry.get("classification", {}).get("title") or book_id

    if args.input:
        book_id, queries = queries_from_results(Path(args.input))
        book_id = args.book_id or book_id
        book_title = _book_title(book_id)
    elif args.book_id:
        book_title = _book_title(args.book_id)
        queries = queries_from_book(book_title)
    else:
        print("Error: --input or --book-id required", file=sys.stderr)
        sys.exit(1)
    if not queries:
        print(f"\n沒有可比對的卡：{book_title}")
        sys.exit(1)
    rows = match(queries, book_title, top_n=args.top, min_score=args.min_score)
    if args.output:
        Path(args.output).write_text(json.dumps({"book_title": book_title, "rows": rows},
                                                ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  [ok] {len(rows)} 張卡的比對結果寫入 {args.output}")
    else:
        print_matches(rows, book_title)


def cmd_ncl_class(args):
    from ncl_class import update_classes
    update_classes(book_id=args.book_id, recheck=args.recheck, dry_run=args.dry_run)


def cmd_log(args):
    print_recent(n=args.n)


def cmd_history(args):
    if not args.book_id:
        print("Error: --book-id required", file=sys.stderr)
        sys.exit(1)
    book_history(args.book_id)


def cmd_process_new(args):
    """
    Full pipeline for new EPUBs (scan → convert → prepare-batch).
    After this, ask Claude Code to classify, then run apply-batch --cards.
    """
    print("=== Step 1: Scan library ===")
    record("process_new_started")
    manifest = scan(verbose=True)

    print("\n=== Step 2: Convert new EPUBs ===")
    pending = get_books_needing_processing(manifest)
    epub_only = [b for b in pending if (b.get("epub_path") or "").endswith(".epub")]
    if not epub_only:
        print("No new EPUBs to convert.")
    else:
        convert_batch(book_ids=[b["id"] for b in epub_only], force=False)

    print("\n=== Step 3: Prepare classification batch ===")
    prepare_batch(limit=args.limit, force=False)

    print("\n" + "=" * 60)
    print("Ready for classification.")
    print("Tell Claude Code:")
    print('  "請分類 pipeline/pending_classify.json 裡的書，輸出到 pipeline/classify_results.json"')
    print("\nThen run:")
    print("  python pipeline/run_pipeline.py apply-batch --cards")


def cmd_status(args):
    manifest = load_manifest()
    books = manifest["books"]
    from collections import Counter
    counts = Counter(v.get("status", "unknown") for v in books.values())
    print(f"=== Book Library Status (last scan: {manifest.get('last_scan', 'never')}) ===")
    print(f"  Total:                  {len(books)}")
    for status, count in sorted(counts.items()):
        print(f"  {status:<28} {count}")
    print(f"\nLog file: {__import__('config').PIPELINE_DIR / 'logs' / 'pipeline.log'}")
    print(f"Activity: {__import__('config').PIPELINE_DIR / 'activity_log.jsonl'}")


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Claude × Obsidian Book Classification Pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # scan
    sub.add_parser("scan", help="Scan Ebooks library and update manifest")

    # status
    sub.add_parser("status", help="Show library status summary")

    # convert
    p_convert = sub.add_parser("convert", help="Convert EPUBs to Markdown")
    p_convert.add_argument("--all", action="store_true")
    p_convert.add_argument("--book", metavar="PATH")
    p_convert.add_argument("--force", action="store_true")

    # process-new (master command)
    p_process_new = sub.add_parser(
        "process-new",
        help="Full pipeline: scan → convert new EPUBs → prepare classify batch",
    )
    p_process_new.add_argument(
        "--limit", type=int, default=20, metavar="N",
        help="Max books per classification batch (default: 20)",
    )

    # prepare-batch
    p_prepare = sub.add_parser("prepare-batch", help="Export books for Claude Code to classify")
    p_prepare.add_argument("--limit", type=int, default=20, metavar="N",
                           help="Max books per batch (default: 20)")
    p_prepare.add_argument("--force", action="store_true",
                           help="Re-export even if already classified")

    # apply-batch
    p_apply = sub.add_parser("apply-batch", help="Apply Claude Code's classification results")
    p_apply.add_argument("--input", metavar="PATH",
                         help=f"Results JSON (default: pipeline/classify_results.json)")
    p_apply.add_argument("--cards", action="store_true",
                         help="Also create Obsidian cards after applying")
    p_apply.add_argument("--dry-run", action="store_true")

    # create-cards
    p_cards = sub.add_parser("create-cards", help="Create Obsidian cards for classified books")
    p_cards.add_argument("--book-id", metavar="ID")
    p_cards.add_argument("--dry-run", action="store_true")

    # prepare-notes
    p_prep_notes = sub.add_parser("prepare-notes", help="Export chapter content for Claude Code to generate notes")
    p_prep_notes.add_argument("--book-id", required=True, metavar="ID")
    p_prep_notes.add_argument("--max-chapters", type=int, default=None, metavar="N",
                              help="限制章節數（預設不限制，整本書都會處理；只有轉檔異常大量章節時才需要用這個暫時限縮）")
    p_prep_notes.add_argument("--tag", default=None, metavar="TAG",
                              help="平行處理多本書時，用書名縮寫當tag避免檔名衝突（輸出變成pending_notes_{tag}.json）")

    # apply-notes
    p_apply_notes = sub.add_parser("apply-notes", help="Apply Claude Code's generated notes to Obsidian")
    p_apply_notes.add_argument("--input", metavar="PATH",
                               help="Notes results JSON (default: pipeline/notes_results.json)")

    # split-notes
    p_split_notes = sub.add_parser("split-notes", help="Split a large pending_notes.json into per-batch files for multiple subagents")
    p_split_notes.add_argument("--max-chars", type=int, default=150_000, metavar="N",
                               help="單一subagent批次的字元上限（預設150,000）")
    p_split_notes.add_argument("--tag", default=None, metavar="TAG",
                               help="平行處理多本書時，用書名縮寫當tag避免檔名衝突（需與同一次prepare-notes/merge-notes的--tag一致）")

    # merge-notes
    p_merge_notes = sub.add_parser("merge-notes", help="Merge notes_results_batch{N}.json files back into one notes_results.json")
    p_merge_notes.add_argument("--book-id", required=True, metavar="ID")
    p_merge_notes.add_argument("--batches", type=int, required=True, metavar="N")
    p_merge_notes.add_argument("--tag", default=None, metavar="TAG",
                               help="平行處理多本書時，用書名縮寫當tag避免檔名衝突（需與同一次prepare-notes/split-notes的--tag一致）")

    # stale-review
    p_stale_review = sub.add_parser("stale-review", help="孤兒卡review：依定義+原文相似度，排序既有卡與這次輸出的候選對應關係（唯讀，不修改任何檔案）")
    p_stale_review.add_argument("--book-id", required=True, metavar="ID")
    p_stale_review.add_argument("--input", metavar="PATH",
                                help="Notes results JSON（預設 pipeline/notes_results.json）")

    # concept-match
    p_cmatch = sub.add_parser("concept-match", help="跨書概念比對：列出其他書的相似概念卡（唯讀，不修改任何檔案）")
    p_cmatch.add_argument("--input", metavar="PATH", help="notes_results JSON：比對這次要新開的卡")
    p_cmatch.add_argument("--book-id", metavar="ID", help="只給這個：比對這本書已在 20_Concepts 的卡")
    p_cmatch.add_argument("--top", type=int, default=5, help="每張卡列幾個候選（預設 5）")
    p_cmatch.add_argument("--min-score", type=float, default=0.3, help="低於這個分數不列（預設 0.3）")
    p_cmatch.add_argument("--output", metavar="PATH", help="寫成 JSON，不印出")

    # reclassify
    p_reclassify = sub.add_parser("reclassify", help="Move book to a different category (3-file sync)")
    p_reclassify.add_argument("--book-id", required=True, metavar="ID")
    p_reclassify.add_argument("--category", required=True, metavar="CAT")
    subfolder_group = p_reclassify.add_mutually_exclusive_group()
    subfolder_group.add_argument("--subfolder", metavar="NAME")
    subfolder_group.add_argument("--no-subfolder", action="store_true")
    p_reclassify.add_argument("--dry-run", action="store_true")

    # onepage-candidates
    p_candidates = sub.add_parser("onepage-candidates", help="Generate one-page quote candidates")
    p_candidates.add_argument("--book-id", required=True, metavar="ID")
    p_candidates.add_argument("--output", metavar="PATH")

    # notebook-stage
    p_stage = sub.add_parser("notebook-stage", help="Copy selected MD/PDF files for NotebookLM")
    p_stage.add_argument("--books", required=True, metavar="PATH")
    p_stage.add_argument("--out", required=True, metavar="DIR")
    p_stage.add_argument("--dry-run", action="store_true")

    # inbox-move
    p_inbox = sub.add_parser("inbox-move", help="Approve and move card from 00_Inbox to 10_Books")
    p_inbox.add_argument("--book-id", required=True, metavar="ID")
    p_inbox.add_argument("--dry-run", action="store_true")

    # ncl-class
    p_class = sub.add_parser("ncl-class", help="Look up 中文圖書分類號 by ISBN and add it to the book cards")
    p_class.add_argument("--book-id", help="Only this book")
    p_class.add_argument("--recheck", action="store_true", help="Also look up books already looked up")
    p_class.add_argument("--dry-run", action="store_true", help="Query and print the counts, write nothing")

    # log
    p_log = sub.add_parser("log", help="Show recent activity log")
    p_log.add_argument("--n", type=int, default=20, metavar="N")

    # history
    p_history = sub.add_parser("history", help="Show history for a specific book")
    p_history.add_argument("--book-id", required=True, metavar="ID")

    args = parser.parse_args()

    commands = {
        "scan": cmd_scan,
        "status": cmd_status,
        "convert": cmd_convert,
        "process-new": cmd_process_new,
        "prepare-batch": cmd_prepare_batch,
        "apply-batch": cmd_apply_batch,
        "create-cards": cmd_create_cards,
        "prepare-notes": cmd_prepare_notes,
        "apply-notes": cmd_apply_notes,
        "split-notes": cmd_split_notes,
        "merge-notes": cmd_merge_notes,
        "stale-review": cmd_stale_review,
        "concept-match": cmd_concept_match,
        "reclassify": cmd_reclassify,
        "onepage-candidates": cmd_onepage_candidates,
        "notebook-stage": cmd_notebook_stage,
        "inbox-move": cmd_inbox_move,
        "ncl-class": cmd_ncl_class,
        "log": cmd_log,
        "history": cmd_history,
    }

    log.debug("Command invoked: %s", args.command)
    commands[args.command](args)


if __name__ == "__main__":
    main()
