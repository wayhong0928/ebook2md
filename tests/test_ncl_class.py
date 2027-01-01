"""ncl-class：用 ISBN 查中文圖書分類號。不連網，查詢結果用假資料。"""
import contextlib
import http.client
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
import ncl_class  # noqa: E402
from create_book_card import _render_book_card  # noqa: E402
from notes import _render_book_notes  # noqa: E402

A, B = "9780000000019", "9780000000026"  # valid check digits, not real books


def record(isbn, title, *classes):
    fields = "".join(
        f'<datafield tag="084"><subfield code="a">{n}</subfield>'
        + (f'<subfield code="2">{src}</subfield>' if src else "") + "</datafield>" for n, src in classes)
    return (f'<record xmlns="http://www.loc.gov/MARC21/slim"><datafield tag="020"><subfield code="a">{isbn} (平裝)</subfield>'
            f'</datafield><datafield tag="245"><subfield code="a">{title} /</subfield></datafield>{fields}</record>')


def response(*records, total=None):
    return (f'<r xmlns="http://www.loc.gov/zing/srw/"><numberOfRecords>{len(records) if total is None else total}'
            f'</numberOfRecords>{"".join(records)}</r>').encode("utf-8")


class IsbnTest(unittest.TestCase):
    def test_find_isbns(self):
        self.assertEqual(ncl_class.find_isbns(f"ISBN 978-0-00-000001-9（平裝） {A} 9780000000018 19780000000019"), [A])


class TitleMatchTest(unittest.TestCase):
    def test_same_book(self):
        for book, rec in (("書名甲乙丙：很長的副標題", "書名甲乙丙 :"), ("系列名1：甲乙", "甲乙 :"),
                          ("某某閱讀技術", "某某閱讀的技術"), ("書名甲乙 (1) 分冊名", "書名甲乙."), ("台甲", "臺甲 /"), ("甲乙_作者", "甲乙"),
                          ("系列名甲04", "系列名甲. 4, 某年 :"), ("甲乙丙（修訂版）", "甲乙丙 :"), ("1,000問", "1000問")):
            self.assertTrue(ncl_class.titles_match(book, rec), (book, rec))

    def test_other_book(self):
        for book, rec in (("書名甲乙丙", "完全不同的書"), ("甲乙丙丁戊", "乙丙"), ("書名甲乙丙", ""), ("1,000問", "10問")):
            self.assertFalse(ncl_class.titles_match(book, rec), (book, rec))


class ClassNumberTest(unittest.TestCase):
    def choose(self, *records):
        return ncl_class.choose_classes("書名甲乙丙", [A], ncl_class.parse_records(response(*records))[1])

    def test_most_common_first_and_all_kept(self):
        n = "ncsclt"
        self.assertEqual(self.choose(record(A, "書名甲乙丙", ("173.1", n)), record(A, "書名甲乙丙", ("176.85.", n)),
                                     record(A, "書名甲乙丙", ("176.85", n))), ["176.85", "173.1"])

    def test_cited_book_and_other_schemes_are_ignored(self):
        self.assertEqual(self.choose(record(A, "被引用的書", ("874.57", "ncsclt"))), [])
        self.assertEqual(self.choose(record(B, "書名甲乙丙", ("874.57", "ncsclt"))), [])
        self.assertEqual(self.choose(record(A, "書名甲乙丙", ("B84", "clc"), ("170", "clc"))), [])

    def test_number_without_source_only_as_fallback(self):
        self.assertEqual(self.choose(record(A, "書名甲乙丙", ("541", None))), ["541"])
        self.assertEqual(self.choose(record(A, "書名甲乙丙", ("541", None), ("177.2", "ncsclt"))), ["177.2"])


class CardTest(unittest.TestCase):
    ENTRY = {"ncl_class": ["177.2"], "epub_path": "D:/Books/cat/Sample.epub"}

    def test_only_one_line_is_added_and_it_is_idempotent(self):
        for nl in ("\n", "\r\n"):
            card = nl.join(["---", 'title: "T"', "sub_categories: []", 'status: "card_only"', "---", "", "正文 sub_categories: x", ""])
            out = ncl_class.add_to_card(card, self.ENTRY)
            self.assertEqual(out.replace(f'ncl_class: ["177.2"]{nl}', "", 1), card)
            self.assertEqual(ncl_class.add_to_card(out, self.ENTRY), out)
            self.assertEqual(ncl_class.add_to_card(card, {"ncl_class": []}), card)
            self.assertEqual(ncl_class.add_to_card(out, {"ncl_class": []}), card)

    def test_block_lists_stay_whole(self):
        card = '---\nsub_categories:\n  - 甲\n- 乙\nncl_class:\n  - "100"\nstatus: x\n---\n'
        self.assertEqual(ncl_class.add_to_card(card, self.ENTRY),
                         '---\nsub_categories:\n  - 甲\n- 乙\nncl_class: ["177.2"]\nstatus: x\n---\n')

    def test_rendered_cards_carry_the_number(self):
        line = 'ncl_class: ["177.2"]\n'
        ch = [{"chapter_num": 1, "title": "Ch1", "summary": "s", "key_quotes": [], "key_concepts": []}]
        self.assertIn(line, _render_book_notes(self.ENTRY, {"title": "T"}, ch, "s"))
        self.assertIn(line, _render_book_card("T", self.ENTRY, {"title": "T"}, Path("Sample.epub"), None))
        self.assertNotIn("ncl_class", _render_book_notes({"epub_path": "x.epub"}, {"title": "T"}, ch, "s"))


class UpdateTest(unittest.TestCase):
    def run_update(self, fetch, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            md, card = Path(tmp) / "b.md", Path(tmp) / "card.md"
            md.write_text(f"ISBN {A}", encoding="utf-8")
            card.write_text("---\nsub_categories: []\n---\n內文\n", encoding="utf-8")
            manifest = {"books": {"書名甲乙丙": {"md_path": str(md), "obsidian_card": str(card)}, "沒有ISBN": {}}}
            with mock.patch.object(ncl_class, "load_manifest", lambda: manifest), \
                    mock.patch.object(ncl_class, "save_manifest") as save, contextlib.redirect_stdout(io.StringIO()):
                ncl_class.update_classes(fetch=fetch, delay=0, **kw)
            return manifest["books"], card.read_text(encoding="utf-8"), save.called

    def test_writes_manifest_and_card(self):
        books, card, saved = self.run_update(lambda i, s: response(record(A, "書名甲乙丙", ("177.2", "ncsclt"))))
        self.assertEqual(books["書名甲乙丙"]["ncl_class"], ["177.2"])
        self.assertEqual(card, '---\nsub_categories: []\nncl_class: ["177.2"]\n---\n內文\n')
        self.assertNotIn("ncl_class", books["沒有ISBN"])
        self.assertTrue(saved)

    def test_reads_every_page(self):
        pages = {1: response(record(A, "書名甲乙丙"), total=2), 2: response(record(A, "書名甲乙丙", ("177.2", "ncsclt")), total=2)}
        books, _, _ = self.run_update(lambda i, s: pages[s])
        self.assertEqual(books["書名甲乙丙"]["ncl_class"], ["177.2"])

    def test_failed_request_is_not_recorded(self):
        def down(error):
            def fetch(isbns, start):
                raise error
            return fetch
        answers = {
            "offline": down(OSError("down")), "cut off": down(http.client.IncompleteRead(b"x")),
            "error message": lambda i, s: b'<r xmlns="http://www.loc.gov/zing/srw/"><diagnostics><d>bad</d></diagnostics></r>',
            "web page": lambda i, s: b"<html><body>maintenance</body></html>",
            "no count": lambda i, s: b'<r xmlns="http://www.loc.gov/zing/srw/"><numberOfRecords/></r>',
            "page missing": lambda i, s: response(record(A, "書名甲乙丙"), total=2) if s == 1 else response(total=2),
        }
        for name, fetch in answers.items():
            with self.subTest(name):
                books, card, _ = self.run_update(fetch)
                self.assertNotIn("ncl_class", books["書名甲乙丙"])
                self.assertNotIn("ncl_class", card)

    def test_dry_run_writes_nothing(self):
        _, card, saved = self.run_update(lambda i, s: response(record(A, "書名甲乙丙", ("177.2", "ncsclt"))), dry_run=True)
        self.assertFalse(saved)
        self.assertNotIn("ncl_class", card)


if __name__ == "__main__":
    unittest.main()
