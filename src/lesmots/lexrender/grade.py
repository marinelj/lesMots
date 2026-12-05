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

The facts guard catches the opposite slip: a reply that drops a fact ("a two-hour
window" becoming "a window", "the null byte" becoming "the byte"). Any reply whose
visible words lose a content word of the answer goes to a facts judge (``grade judge``),
which lists the facts the rewrite drops or changes. A reply with a dropped fact is wrong
(``dropped``), whatever it links. Without a facts ruling the grade is unchanged, so score
a run with ``--meaning`` set to the judge's rulings file.

Case fields on top of v2's (``id``, ``kind``, ``text``, ``expect_any``, ``expect_none``):

- ``expect_all``: several phrases belong; the grade is 0.5 + 0.5 x the share linked. An
  item may list alternatives as ``"a|b"``.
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
import sys
from collections import Counter
from pathlib import Path

from .candidates import STOPWORDS, _stem
from .evaluate import LEXICON, Lexicon, drop_common_markers, load_cases, repair_markers, score
from .naturalness import add_critic_args, make_critic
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


def visible(reply: str) -> str:
    """The reply as a reader sees it: each marker replaced by its words."""
    return MARKER.sub(lambda m: m.group(2), reply or "")


def dropped_words(text: str, reply: str) -> list[str]:
    """Content words (stemmed) of the answer that the reply no longer shows anywhere,
    marker words included. A phrase that stands in for the answer's words drops them
    legitimately, so these only flag a reply for the facts judge."""
    return sorted(_content(text) - _content(visible(reply)))


def grade(lex: Lexicon, case: dict, reply: str, meaning_ok: bool | None = None,
          forced: list[str] | None = None, dropped: list[str] | None = None) -> dict:
    """Grade one reply: the v1/v2 checks plus ``grade``, ``verdict`` and the reasons.

    ``meaning_ok`` is a reviewer's ruling on a reply that adds words (None = no ruling).
    ``forced`` is the meaning judge's list of linked entries that don't fit (None = not
    judged): any forced link the key doesn't name makes the reply wrong, and a judged
    reply with none forced counts as meaning kept. ``dropped`` is the facts judge's list
    of facts the reply drops or changes (None = not judged): any makes the reply wrong."""
    reply = drop_common_markers(lex, (reply or "").strip())
    base = score(lex, {**case, "expect_any": [], "expect_none": False}, reply)
    used = base["used"]
    structural = all(base["checks"].values())
    accept = set(case.get("accept", []))
    wrong = [e for e in used if e in set(case.get("forbid", []))]
    if case.get("expect_none"):
        wrong += [e for e in used if e not in accept and e not in wrong]
    added = added_words(case["text"], reply)
    # the key outranks the judge: a forced ruling counts only on an entry the key
    # doesn't name (an expected target, or one listed in accept)
    named = accept | {x for t in case.get("expect_all") or case.get("expect_any") or []
                      for x in t.split("|")}
    forced = [e for e in forced or [] if e not in named] if forced is not None else None
    if forced:
        wrong += [e for e in forced if e in used and e not in wrong]
    elif forced is not None and meaning_ok is None:
        meaning_ok = True

    targets = case.get("expect_all") or case.get("expect_any") or []
    # an expect_all item may name alternatives, "flaky|flaky-2": either one counts
    linked = [t for t in targets if set(t.split("|")) & set(used)]
    if case.get("expect_all"):
        hit = len(set(linked)) / len(set(targets))
    else:
        hit = 1.0 if linked else 0.0

    if not structural:
        g, verdict = WRONG, "broken"
    elif wrong:
        g, verdict = WRONG, ("forced" if case.get("expect_none") or set(wrong) - set(
            case.get("forbid", [])) else "forbidden")
    elif added and meaning_ok is False:
        g, verdict = WRONG, "changed"
    elif dropped:
        g, verdict = WRONG, "dropped"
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
            "used": used, "wrong": wrong, "added": added,
            "dropped": dropped_words(case["text"], reply), "facts": dropped or [], "hit": hit,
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


# --- meaning judge -------------------------------------------------------------------

def to_judge(case: dict, result: dict) -> bool:
    """A reply needs the judge when it links an entry the answer key doesn't name, or
    adds words: the grader alone would call a wrong extra link ("the score {{can't be
    gamed}}") a safe miss."""
    known = set(case.get("expect_any", [])) | {
        e for t in case.get("expect_all", []) for e in t.split("|")} | set(
        case.get("accept", [])) | set(case.get("forbid", []))
    extra = [e for e in result["used"] if e not in known]
    return bool(result["used"]) and (bool(extra) or bool(result["added"]))


def judge_replies(lex: Lexicon, items: list[tuple[str, str, str]], critic, *,
                  batch: int = 8, workers: int = 4) -> dict[str, list[str]]:
    """Ask the critic about every ``(key, original, reply)``; returns ``{key: forced entry
    ids}``. Items the critic skips or answers malformed get no ruling (left out)."""
    from concurrent.futures import ThreadPoolExecutor

    from .naturalness import CRITIC_SYSTEM, _parse_json, critic_prompt, markers

    chunks = [items[i:i + batch] for i in range(0, len(items), batch)]

    def ask(chunk):
        try:
            return chunk, _parse_json(critic(critic_prompt(lex, chunk), CRITIC_SYSTEM))
        except Exception as exc:  # no ruling for this chunk; rerun to fill it in
            print(f"judge failed on {len(chunk)} items: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return chunk, {}

    out: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for chunk, data in pool.map(ask, chunks):
            for key, _original, reply in chunk:
                found = data.get(key) if isinstance(data, dict) else None
                verdicts = found.get("verdicts") if isinstance(found, dict) else None
                marks = markers(reply)
                if isinstance(verdicts, list) and len(verdicts) == len(marks):
                    out[key] = [e for (e, _), v in zip(marks, verdicts, strict=True)
                                if str(v).strip().lower() == "forced"]
    return out


FACTS_SYSTEM = (
    "You check rewrites for a language-learning tool. A rewrite links phrases from the "
    "reader's lexicon into a text, and it must keep every fact of the text. Output JSON only."
)

FACTS_QUESTION = (
    "For each item, compare the REWRITE with the ORIGINAL and list every fact a reader of "
    "the rewrite can no longer recover: a number, amount, duration, size, name, place, "
    "time, who did what to what, a condition or negation, or a qualifier whose loss changes "
    "the claim (\"only\", \"never\", \"at least\", \"completely\"). Words inside "
    "{{entry-id|words}} markers are part of the rewrite. An idiom or phrase that conveys the "
    "same information in other words keeps the fact, even when it is more figurative: "
    "\"right away\" becoming \"in a flash\" keeps it, and so does \"you don't need to "
    "act on it\" becoming \"I wouldn't worry about it\". \"A 30-minute call\" becoming "
    "\"a call\" drops \"30-minute\". Do not list changes of style, tone, word order, "
    "emphasis or register. Quote each dropped fact in the ORIGINAL's words, at most five "
    "words each. Give an empty list when every fact is kept."
)


def to_check_facts(case: dict, result: dict) -> bool:
    """A reply needs the facts judge when its visible words lose a content word of the
    answer and it isn't already wrong."""
    return result["grade"] > WRONG and bool(result.get("dropped"))


def facts_prompt(items: list[tuple[str, str, str]]) -> str:
    parts = [FACTS_QUESTION, "",
             'Reply with only a JSON object: {"<id>": {"dropped": ["<original words>", ...]}, ...}']
    for item_id, original, reply in items:
        parts += ["", f"=== ITEM {item_id} ===", "ORIGINAL:", original, "REWRITE:", reply]
    return "\n".join(parts)


def judge_facts(items: list[tuple[str, str, str]], critic, *, batch: int = 8,
                workers: int = 4) -> dict[str, list[str]]:
    """Ask the critic which facts each ``(key, original, reply)`` drops; returns ``{key:
    dropped facts}``. Items the critic skips or answers malformed get no ruling."""
    from concurrent.futures import ThreadPoolExecutor

    from .naturalness import _parse_json

    chunks = [items[i:i + batch] for i in range(0, len(items), batch)]

    def ask(chunk):
        try:
            return chunk, _parse_json(critic(facts_prompt(chunk), FACTS_SYSTEM))
        except Exception as exc:  # no ruling for this chunk; rerun to fill it in
            print(f"facts judge failed on {len(chunk)} items: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return chunk, {}

    out: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for chunk, data in pool.map(ask, chunks):
            for key, _original, _reply in chunk:
                found = data.get(key) if isinstance(data, dict) else None
                facts = found.get("dropped") if isinstance(found, dict) else None
                if isinstance(facts, list) and all(isinstance(f, str) for f in facts):
                    out[key] = [f.strip() for f in facts if f.strip()]
    return out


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
                   help='rulings: {"id", "reply", "ok"} from a reviewer, or '
                        '{"id", "reply", "forced"} and {"id", "reply", "dropped"} '
                        'from grade judge')
    p.add_argument("--out", type=Path)

    p = sub.add_parser("judge", help="ask a critic model about links the key doesn't name "
                       "and about facts a reply drops")
    p.add_argument("--cases", type=Path, required=True)
    p.add_argument("graded", type=Path, nargs="+", help="graded runs (grade score --out)")
    p.add_argument("--rulings", type=Path, required=True,
                   help="JSONL of rulings; existing rows are kept and not asked again")
    p.add_argument("--batch", type=int, default=8)
    p.add_argument("--workers", type=int, default=4)
    add_critic_args(p)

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
    if args.cmd == "judge":
        critic = make_critic(args)
        if critic is None:
            raise SystemExit("judge needs --critic-codex-url or --critic-base-url")
        old = _read(args.rulings) if args.rulings.exists() else []
        done = {(r["id"], r["reply"].strip()) for r in old if "forced" in r}
        done_facts = {(r["id"], r["reply"].strip()) for r in old if "dropped" in r}
        todo, meta, ftodo, fmeta = [], {}, [], {}
        for path in args.graded:
            for r in _read(path):
                case = cases.get(r["id"])
                key = (r["id"], (r.get("reply") or "").strip())
                if not case:
                    continue
                if key not in done and key not in meta.values() and to_judge(case, r):
                    meta[str(len(todo))] = key
                    todo.append((str(len(todo)), case["text"], key[1]))
                if key not in done_facts and key not in fmeta.values() and to_check_facts(
                        case, r):
                    fmeta[str(len(ftodo))] = key
                    ftodo.append((str(len(ftodo)), case["text"], key[1]))
        print(f"{len(todo)} replies to judge for links, {len(ftodo)} for facts",
              file=sys.stderr)
        forced = judge_replies(lex, todo, critic, batch=args.batch, workers=args.workers)
        facts = judge_facts(ftodo, critic, batch=args.batch, workers=args.workers)
        with args.rulings.open("a") as f:
            for k, f_ids in forced.items():
                cid, reply = meta[k]
                f.write(json.dumps({"id": cid, "reply": reply, "forced": f_ids},
                                   ensure_ascii=False) + "\n")
            for k, lost in facts.items():
                cid, reply = fmeta[k]
                f.write(json.dumps({"id": cid, "reply": reply, "dropped": lost},
                                   ensure_ascii=False) + "\n")
        print(json.dumps({"asked": len(todo), "ruled": len(forced),
                          "with_forced": sum(bool(v) for v in forced.values()),
                          "facts_asked": len(ftodo), "facts_ruled": len(facts),
                          "with_dropped": sum(bool(v) for v in facts.values())}, indent=2))
        return 0
    rows = _read(args.meaning) if args.meaning else []
    rulings = {(r["id"], r["reply"].strip()): r["ok"] for r in rows if "ok" in r}
    judged = {(r["id"], r["reply"].strip()): r["forced"] for r in rows if "forced" in r}
    lost = {(r["id"], r["reply"].strip()): r["dropped"] for r in rows if "dropped" in r}
    results = []
    for r in _read(args.outputs):
        if r["id"] in cases:
            reply = repair_markers(lex, r["reply"]) if args.repair else r["reply"]
            key = (r["id"], (reply or "").strip())
            results.append({**grade(lex, cases[r["id"]], reply, rulings.get(key),
                                    judged.get(key), lost.get(key)), "reply": reply})
    if args.out:
        args.out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results))
    print(json.dumps(summarize(results), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
