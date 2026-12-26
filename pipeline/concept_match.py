"""
Cross-book concept matching (read-only).

Phase 2 used to create every concept card in isolation, so the same idea
explained by two books ended up as two unrelated cards. This module lists,
for each card of one book, the most similar cards that come from *other*
books, so a human (or Claude) can decide: reuse the existing card (rename the
new card to the existing title; apply-notes then appends the new source), or
keep both and link them via related_concepts.

Two inputs:
  - a notes_results JSON (cards about to be created by apply-notes), or
  - a book id (cards already in 20_Concepts for that book; used for old books).

Similarity: half title score (see _title_score), half TF-IDF weighted
character-bigram cosine over title + definition + quote (scaled, capped at 1).
Bigrams suit CJK text without a tokenizer; IDF keeps filler bigrams such as
"一種" from dominating. A high score is only a candidate — read both cards.

Speed: parsed cards are cached next to this script (CARDS_CACHE, gitignored)
and only files whose mtime or size changed are read again. Candidates are
shortlisted through inverted indexes, then scored with _cos and _title_score,
so results are the same as scoring every card.

Never writes to the vault.
"""
import json
import math
import os
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from config import VAULT_ROOT

_SOURCE_INLINE = re.compile(r'^source_book:\s*"\[\[(.*?)\]\]"\s*$', re.M)
_SOURCE_BLOCK = re.compile(r'^source_book:[ \t]*\n((?:[ \t]+-[ \t]*"\[\[.*?\]\]"[ \t]*\n)+)', re.M)
_DEF = re.compile(r'## 定義\s*\n(.*?)(?=\n## |\Z)', re.S)
_QUOTE = re.compile(r'## 原文\s*\n(.*?)(?=\n## |\Z)', re.S)
_TITLE = re.compile(r'^title:\s*"(.*?)"\s*$', re.M)
_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)
TEXT_SCALE = 4.0
CARDS_CACHE = Path(__file__).with_name(".concept_cards_cache.json")
CACHE_VERSION = 1  # bump when _parse_card changes


def card_sources(text: str) -> list[str]:
    """Book titles in a concept card's source_book field.

    Accepts the single form  source_book: "[[A]]"  and the list form
    source_book:\\n  - "[[A]]"\\n  - "[[B]]"  (written once a second book
    reuses the card)."""
    m = _SOURCE_INLINE.search(text)
    if m:
        return [m.group(1)]
    m = _SOURCE_BLOCK.search(text)
    if m:
        return re.findall(r'"\[\[(.*?)\]\]"', m.group(1))
    return []


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"^\s*>\s?", "", text, flags=re.M)  # blockquote markers
    text = re.sub(r"（\[\[.*?\]\]）", "", text)         # source tags under 原文
    return _NON_WORD.sub("", text)


def _bigrams(text: str) -> list[str]:
    s = _norm(text)
    if len(s) < 2:
        return [s] if s else []
    return [s[i:i + 2] for i in range(len(s) - 1)]


def _title_score(a: str, b: str, idf: dict | None = None) -> float:
    """1.0 for the same title; 0.5–1.0 when one title contains the other
    (scaled by length, so 醫療傷害/醫療傷害學 beats 性/可選擇性); otherwise
    IDF-weighted bigram Dice, so shared generic suffixes such as 效應 or
    症候群 count for little."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    short, long_ = sorted((na, nb), key=len)
    if len(short) >= 2 and short in long_:
        return 0.5 + 0.5 * len(short) / len(long_)
    ga, gb = set(_bigrams(a)), set(_bigrams(b))
    if not ga or not gb:
        return 0.0
    w = (lambda t: idf.get(t, 1.0)) if idf else (lambda t: 1.0)
    shared = sum(w(t) for t in ga & gb)
    return 2 * shared / (sum(w(t) for t in ga) + sum(w(t) for t in gb))


def _parse_card(text: str, stem: str) -> dict:
    tm, dm, qm = _TITLE.search(text), _DEF.search(text), _QUOTE.search(text)
    return {
        "title": tm.group(1) if tm else stem,
        "file": stem,
        "sources": card_sources(text),
        "definition": dm.group(1).strip() if dm else "",
        "quote": qm.group(1).strip() if qm else "",
    }


def _read_cache(cache: Path | None, concepts_dir: Path) -> dict:
    if cache is None:
        return {}
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if data["version"] == CACHE_VERSION and data["dir"] == str(concepts_dir):
            return data["cards"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _write_cache(cache: Path, concepts_dir: Path, cards: dict) -> None:
    tmp = cache.with_name(f"{cache.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({"version": CACHE_VERSION, "dir": str(concepts_dir), "cards": cards},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache)
    except OSError:  # another run holds the file; the next run will write it
        tmp.unlink(missing_ok=True)


def load_cards(concepts_dir: Path, cache: Path | None = None) -> list[dict]:
    """All concept cards, sorted by path. With cache, unchanged files are not
    opened again."""
    old, new, read = _read_cache(cache, concepts_dir), {}, 0
    for p in sorted(concepts_dir.glob("*.md")):
        try:
            key = None
            if cache is not None:
                st = p.stat()
                key = [st.st_mtime_ns, st.st_size]
                if p.name in old and old[p.name][0] == key:
                    new[p.name] = old[p.name]
                    continue
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        read += 1
        new[p.name] = [key, _parse_card(text, p.stem)]
    if cache is not None and (read or len(new) != len(old)):
        _write_cache(cache, concepts_dir, new)
    return [card for _, card in new.values()]


class _Index:
    """TF-IDF vectors of character bigrams for a fixed corpus of cards."""

    def __init__(self, docs: list[str]):
        grams = [Counter(_bigrams(d)) for d in docs]
        df = Counter()
        for g in grams:
            df.update(g.keys())
        n = len(docs)
        self.idf = {t: math.log((n + 1) / (c + 1)) + 1 for t, c in df.items()}
        self.vecs = [self.vector_from_counts(g) for g in grams]

    def vector_from_counts(self, counts: Counter) -> dict:
        idf_default = math.log(len(self.idf) + 1) + 1
        v = {t: c * self.idf.get(t, idf_default) for t, c in counts.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    def vector(self, text: str) -> dict:
        return self.vector_from_counts(Counter(_bigrams(text)))


def _cos(a: dict, b: dict) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(t, 0.0) for t, x in a.items())


def _shortlist(title: str, qv: dict, norms: list[str], idf: dict, weight: list[float],
               title_post: dict, text_post: dict, top_n: int, min_score: float) -> list[int]:
    """Corpus positions that can reach the top_n, in corpus order.

    Computes the same scores as _cos and _title_score from inverted indexes.
    The margins cover rounding to 3 decimals and float summation order."""
    n = len(norms)
    text = [0.0] * n
    for t, x in qv.items():
        for i, y in text_post.get(t, ()):
            text[i] += x * y
    ts = [0.0] * n
    nq, gq = _norm(title), set(_bigrams(title))
    if nq:
        shared = defaultdict(float)
        for t in gq:
            for i in title_post.get(t, ()):
                shared[i] += idf[t]
        wq = sum(idf.get(t, 1.0) for t in gq)
        for i, x in shared.items():
            ts[i] = 2 * x / (wq + weight[i])
        for i, nb in enumerate(norms):
            if not nb:
                continue
            if nb == nq:
                ts[i] = 1.0
            else:
                short, long_ = (nq, nb) if len(nq) <= len(nb) else (nb, nq)
                if len(short) >= 2 and short in long_:
                    ts[i] = 0.5 + 0.5 * len(short) / len(long_)
    approx = [0.5 * a + 0.5 * min(1.0, TEXT_SCALE * b) for a, b in zip(ts, text)]
    keep = [i for i, s in enumerate(approx) if s >= min_score - 1e-9]
    if 0 < top_n < len(keep):
        cut = sorted((approx[i] for i in keep), reverse=True)[top_n - 1] - 0.002
        keep = [i for i in keep if approx[i] >= cut]
    return keep


def match(queries: list[dict], book_title: str, concepts_dir: Path | None = None,
          top_n: int = 5, min_score: float = 0.3) -> list[dict]:
    """For each query card, the top cards from other books.

    queries: dicts with title / definition / quote (or source_quote).
    book_title: the query book; cards that already list it are excluded.
    """
    cache = None if concepts_dir else CARDS_CACHE
    concepts_dir = concepts_dir or (VAULT_ROOT / "20_Concepts")
    corpus = [c for c in load_cards(concepts_dir, cache) if book_title not in c["sources"]]
    if not corpus:
        return []
    index = _Index([f'{c["title"]} {c["definition"]} {c["quote"]}' for c in corpus])
    norms = [_norm(c["title"]) for c in corpus]
    grams = [set(_bigrams(c["title"])) for c in corpus]
    title_df = Counter(t for g in grams for t in g)
    title_idf = {t: math.log((len(corpus) + 1) / (n + 1)) + 1 for t, n in title_df.items()}
    title_weight = [sum(title_idf[t] for t in g) for g in grams]
    title_post = defaultdict(list)
    for i, g in enumerate(grams):
        for t in g:
            title_post[t].append(i)
    qvecs = [index.vector(f'{q["title"]} {q.get("definition", "")} {q.get("quote") or q.get("source_quote", "")}')
             for q in queries]
    wanted = {t for v in qvecs for t in v}
    text_post = defaultdict(list)
    for i, v in enumerate(index.vecs):
        for t in wanted & v.keys():
            text_post[t].append((i, v[t]))

    out = []
    for q, qv in zip(queries, qvecs):
        scored = []
        for i in _shortlist(q["title"], qv, norms, title_idf, title_weight, title_post,
                            text_post, top_n, min_score):
            c = corpus[i]
            text = _cos(qv, index.vecs[i])
            title = _title_score(q["title"], c["title"], title_idf)
            # bigram cosine of short definitions rarely exceeds 0.3; on real
            # cards 0.12+ already marks the same idea under another name
            score = 0.5 * title + 0.5 * min(1.0, TEXT_SCALE * text)
            if score >= min_score:
                scored.append({"score": round(score, 3), "title_score": round(title, 3),
                               "text_score": round(text, 3), "title": c["title"],
                               "file": c["file"], "sources": c["sources"],
                               "definition": c["definition"]})
        scored.sort(key=lambda s: s["score"], reverse=True)
        out.append({"title": q["title"], "definition": q.get("definition", ""),
                    "candidates": scored[:top_n]})
    out.sort(key=lambda r: r["candidates"][0]["score"] if r["candidates"] else 0, reverse=True)
    return out


def queries_from_results(results_path: Path) -> tuple[str, list[dict]]:
    data = json.loads(results_path.read_text(encoding="utf-8"))
    return data.get("book_id", ""), data.get("concept_cards", [])


def queries_from_book(book_title: str, concepts_dir: Path | None = None) -> list[dict]:
    cache = None if concepts_dir else CARDS_CACHE
    concepts_dir = concepts_dir or (VAULT_ROOT / "20_Concepts")
    return [c for c in load_cards(concepts_dir, cache) if book_title in c["sources"]]


def print_matches(rows: list[dict], book_title: str) -> None:
    hit = [r for r in rows if r["candidates"]]
    print(f"\n=== 跨書概念比對：{book_title}（{len(rows)} 張，{len(hit)} 張有其他書的候選）===")
    print("分數 = 標題相似與內文相似（定義＋原文，×4 封頂 1）各半。分數高只是候選，要讀兩張卡再決定沿用、連結或不理。\n")
    for r in hit:
        print(f"[本書] {r['title']}：{r['definition'][:70]}")
        for c in r["candidates"]:
            src = "、".join(c["sources"]) or "?"
            print(f"    {c['score']:.2f}（標題 {c['title_score']:.2f}／內文 {c['text_score']:.2f}）"
                  f"{c['title']}《{src}》：{c['definition'][:50]}")
        print()
