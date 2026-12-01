"""Graded scoring for test v3: right, safe miss or wrong, instead of pass or fail.

Test v1 and v2 score each reply pass or fail, and by 2026-11-30 every trained model passed
the same 79 of the 94 v2 cases, so ties were all the test could show. Test v3 grades each
reply on three levels, so a wrong link costs more than a missed one:

- ``1`` (right): the expected phrase is linked (or, in a case where no phrase belongs, no
  phrase is), nothing on the case's ``forbid`` list is linked, and the meaning survives.
- ``0.5`` (safe miss): nothing is wrong, but the expected phrase is missing.
- ``0`` (wrong): a structural check fails, a forbidden phrase is linked, or a phrase is
  forced into a case where none belongs.

The meaning guard: a reply that adds content words the answer didn't have, outside its
markers ("It is difficult to overemphasize", "a clear distinction"), may have changed the
meaning, so it is ``unverified`` and earns at most 0.5 until a reviewer (Marine, or a judge
model) rules on it. A ``meaning`` file of ``{"id", "reply", "ok": true|false}`` rows holds
those rulings: ``ok`` restores the normal grade, ``false`` makes it 0.

Case fields on top of v2's (``id``, ``kind``, ``text``, ``expect_any``, ``expect_none``):

- ``expect_all``: several phrases belong; the grade is 0.5 + 0.5 x the share linked.
- ``accept``: entries that are fine to link here but don't earn the hit. In an
  ``expect_none`` case these are the only entries that may be linked.
- ``forbid``: near-miss entries a model is tempted by but that change the meaning
  ("perceive" for "feel the shake"). Linking one grades the reply 0.
- ``section`` and ``exposure`` (how often the entry was a training target): for coverage
  reports only.

``compare`` pairs two result files case by case: mean grades, a bootstrap interval for the
difference and an exact sign test, plus McNemar on full credit. ``disagree`` reads the
results of several models on a candidate pool and lists the cases they don't all get
right, the raw material for the frozen test.

Usage::

    python -m lesmots.lexrender.grade score --cases POOL.jsonl --outputs a.jsonl --out a-g.jsonl
    python -m lesmots.lexrender.grade compare a-g.jsonl b-g.jsonl
    python -m lesmots.lexrender.grade disagree a-g.jsonl b-g.jsonl c-g.jsonl --out keep.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
from collections import Counter
from pathlib import Path

from .candidates import STOPWORDS, _stem
from .evaluate import LEXICON, Lexicon, drop_common_markers, load_cases, repair_markers, score
from .render import MARKER

RIGHT, MISS, WRONG = 1.0, 0.5, 0.0

_WORD = re.compile(r"[a-z][a-z-]+(?:'[a-z]+)?")
# words a rewrite needs to fit a phrase in without adding meaning ("must remain intact")
LIGHT = frozenset([
    "a", "an", "the", "and", "or", "but", "if", "so", "as", "at", "by", "for", "from",
    "in", "into", "of", "off", "on", "onto", "out", "over", "to", "up", "with", "be",
    "am", "is", "are", "was", "were", "been", "being", "do", "does", "did", "have",
    "has", "had", "will", "would", "can", "could", "shall", "should", "may", "might",
    "must", "not", "no", "it", "its", "this", "that", "these", "those", "there", "here",
    "which", "who", "what", "when", "where", "how", "than", "then", "also", "just",
    "still", "even", "only", "very", "quite", "really", "one", "ones", "thing",
    "things", "way", "become", "becomes", "became", "remain", "remains", "remained",
    "stay", "stays", "stayed", "keep", "keeps", "kept", "get", "gets", "got", "make",
    "makes", "made", "able", "too", "before", "after", "between", "them", "they",
]) | STOPWORDS


def _content(text: str) -> set[str]:
    out = set()
    for w in _WORD.findall((text or "").lower().replace("\u2019", "'")):
        if "'" in w:  # possessives and contractions: "report's" -> "report", "I'm" -> skip
            w = w.split("'")[0] if w.endswith("'s") else ""
        if len(w) <= 2 or w in LIGHT:
            continue
        if w.endswith("ly") and len(w) > 5:
            w = w[:-2]  # "regularly" -> "regular"
        out.add(_stem(w))
    return out


def added_words(text: str, reply: str) -> list[str]:
    """Content words (stemmed) in the reply, outside markers, that the answer didn't have.

    The words inside a marker are the lexicon phrase and may be new; anything else that
    is new ("It is difficult to overemphasize", "Euclidean geometry" from "flat-plane
    geometry" outside a marker) means the model added meaning."""
    outside = MARKER.sub(" ", reply or "")
    return sorted(_content(outside) - _content(text))


def grade(lex: Lexicon, case: dict, reply: str, meaning_ok: bool | None = None) -> dict:
    """Grade one reply: the v1/v2 checks plus ``grade``, ``verdict`` and the reasons.

    ``meaning_ok`` is a reviewer's ruling on a reply that adds words (None = no ruling)."""
    reply = drop_common_markers(lex, (reply or "").strip())
    base = score(lex, {**case, "expect_any": [], "expect_none": False}, reply)
    used = base["used"]
    structural = all(base["checks"].values())
    accept = set(case.get("accept", []))
    wrong = [e for e in used if e in set(case.get("forbid", []))]
    if case.get("expect_none"):
        wrong += [e for e in used if e not in accept and e not in wrong]
    added = added_words(case["text"], reply)

    targets = case.get("expect_all") or case.get("expect_any") or []
    linked = [e for e in targets if e in used]
    if case.get("expect_all"):
        hit = len(set(linked)) / len(set(targets))
    else:
        hit = 1.0 if linked else 0.0

    if not structural:
        g, verdict = WRONG, "broken"
    elif wrong:
        g, verdict = WRONG, "forced" if case.get("expect_none") else "forbidden"
    elif added and meaning_ok is False:
        g, verdict = WRONG, "changed"
    elif case.get("expect_none"):
        g, verdict = RIGHT, "right"
    elif targets:
        g = MISS + (RIGHT - MISS) * hit if case.get("expect_all") else (RIGHT if hit else MISS)
        verdict = "right" if g == RIGHT else "miss"
    else:  # open and protected cases: any correct phrase is right, none is a safe miss
        g = RIGHT if used or case["kind"] == "protected" else MISS
        verdict = "right" if g == RIGHT else "miss"
    if added and meaning_ok is None and g > MISS:
        g, verdict = MISS, "unverified"
    return {"id": case["id"], "kind": case["kind"], "grade": g, "verdict": verdict,
            "used": used, "wrong": wrong, "added": added, "hit": hit,
            "checks": base["checks"], "bad_markers": base["bad_markers"],
            "stray": base["stray"], "section": case.get("section"),
            "exposure": case.get("exposure")}


def summarize(results: list[dict]) -> dict:
    n = len(results)
    by_kind: dict[str, list[float]] = {}
    for r in results:
        by_kind.setdefault(r["kind"], []).append(r["grade"])
    return {
        "cases": n,
        "mean_grade": round(sum(r["grade"] for r in results) / n, 4) if n else 0.0,
        "verdicts": dict(Counter(r["verdict"] for r in results).most_common()),
        "by_kind": {k: f"{sum(v):g}/{len(v)}" for k, v in sorted(by_kind.items())},
        # exposures count only in replies that aren't wrong
        "phrases_per_case": round(sum(len(r["used"]) for r in results if r["grade"] > 0)
                                  / n, 2) if n else 0.0,
    }


# --- paired comparison ---------------------------------------------------------------

def _binom_two_sided(k: int, n: int) -> float:
    """Exact two-sided sign-test p value for k successes of n at p = 0.5."""
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(k, n - k) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def compare(a: list[dict], b: list[dict], *, boots: int = 10000, seed: int = 0) -> dict:
    """Pair two graded runs on the cases both hold."""
    ga = {r["id"]: r["grade"] for r in a}
    gb = {r["id"]: r["grade"] for r in b}
    ids = sorted(set(ga) & set(gb))
    diffs = [ga[i] - gb[i] for i in ids]
    n = len(ids)
    rng = random.Random(seed)
    means = sorted(sum(rng.choice(diffs) for _ in range(n)) / n for _ in range(boots)) if n else [0]
    better = sum(d > 0 for d in diffs)
    worse = sum(d < 0 for d in diffs)
    full_a = sum(ga[i] == RIGHT and gb[i] != RIGHT for i in ids)
    full_b = sum(gb[i] == RIGHT and ga[i] != RIGHT for i in ids)
    return {
        "cases": n,
        "mean_a": round(sum(ga[i] for i in ids) / n, 4) if n else 0.0,
        "mean_b": round(sum(gb[i] for i in ids) / n, 4) if n else 0.0,
        "mean_diff": round(sum(diffs) / n, 4) if n else 0.0,
        "diff_95ci": [round(means[int(0.025 * len(means))], 4),
                      round(means[min(len(means) - 1, int(0.975 * len(means)))], 4)],
        "a_better": better, "b_better": worse,
        "sign_test_p": round(_binom_two_sided(better, better + worse), 4),
        "full_credit_only_a": full_a, "full_credit_only_b": full_b,
        "mcnemar_p": round(_binom_two_sided(full_a, full_a + full_b), 4),
    }


def disagree(runs: dict[str, list[dict]]) -> list[dict]:
    """Every case some model doesn't get fully right, with each model's grade.

    ``spread`` > 0 means the models disagree (they separate models); spread 0 with a
    grade below 1 means all of them miss it the same way (check it isn't a bad case)."""
    grades: dict[str, dict[str, float]] = {}
    for name, results in runs.items():
        for r in results:
            grades.setdefault(r["id"], {})[name] = r["grade"]
    out = []
    for cid, g in sorted(grades.items()):
        if len(g) < len(runs) or min(g.values()) == RIGHT:
            continue
        out.append({"id": cid, "grades": g, "spread": max(g.values()) - min(g.values()),
                    "mean": round(sum(g.values()) / len(g), 3)})
    return out


# --- command line --------------------------------------------------------------------

def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lesmots.lexrender.grade",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("--lexicon", type=Path, default=LEXICON)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("score", help="grade replies (an evaluate run --out file works)")
    p.add_argument("--cases", type=Path, required=True)
    p.add_argument("--outputs", type=Path, required=True,
                   help='JSONL with "id" and "reply" for each case')
    p.add_argument("--repair", action="store_true", help="repair_markers before grading")
    p.add_argument("--meaning", type=Path,
                   help='reviewer rulings on unverified replies: {"id", "reply", "ok"} rows')
    p.add_argument("--out", type=Path)

    p = sub.add_parser("compare", help="pair two graded runs case by case")
    p.add_argument("a", type=Path)
    p.add_argument("b", type=Path)

    p = sub.add_parser("disagree", help="cases a set of graded runs don't all get right")
    p.add_argument("runs", type=Path, nargs="+")
    p.add_argument("--out", type=Path)

    args = ap.parse_args(argv)
    if args.cmd == "compare":
        print(json.dumps(compare(_read(args.a), _read(args.b)), indent=2))
        return 0
    if args.cmd == "disagree":
        rows = disagree({p.stem: _read(p) for p in args.runs})
        if args.out:
            args.out.write_text("".join(json.dumps(r) + "\n" for r in rows))
        split = sum(r["spread"] > 0 for r in rows)
        print(json.dumps({"not_all_right": len(rows), "models_disagree": split,
                          "all_miss_alike": len(rows) - split}, indent=2))
        return 0

    lex = Lexicon.load(args.lexicon)
    cases = {c["id"]: c for c in load_cases(args.cases)}
    rulings = {(r["id"], r["reply"].strip()): r["ok"]
               for r in (_read(args.meaning) if args.meaning else [])}
    results = []
    for r in _read(args.outputs):
        if r["id"] in cases:
            reply = repair_markers(lex, r["reply"]) if args.repair else r["reply"]
            ok = rulings.get((r["id"], (reply or "").strip()))
            results.append({**grade(lex, cases[r["id"]], reply, ok), "reply": reply})
    if args.out:
        args.out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results))
    print(json.dumps(summarize(results), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
