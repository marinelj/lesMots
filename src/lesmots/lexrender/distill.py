"""Training data for a dedicated render model, distilled from a strong teacher model.

Three stages, all resumable, with every intermediate file kept in one ``--out`` folder:

1. ``seed``: the teacher writes short assistant-style answers. Most of them express the
   meaning of a chosen lexicon entry in plain words, *without* its phrase, so there is
   something to rewrite. The rest are plain answers with no target.
2. ``rewrite``: the teacher rewrites each answer the way the render model should, given
   the same short candidate list the student will see (``candidates.CandidateIndex``).
   The policy is aggressive: as many phrases as fit grammatically and keep the meaning.
   ``natural`` (optional, between 2 and 3): a critic undoes the phrases a fluent writer
   would not have chosen ("forced" phrases), restoring the answer's own wording. The
   structural checks below can't see those; see :mod:`.naturalness`.
3. ``export``: every rewrite is checked with the render scorer's rules (valid markers on
   offered entries only, code and URLs untouched, unmarked sentences unchanged, and at
   least one phrase when the answer had a target). Passing pairs become MLX-LM chat
   examples (``train.jsonl`` / ``valid.jsonl``); the rest go to ``rejected.jsonl``.

Answers too close to any held-out test case (``eval/render/cases.jsonl``, split ``test``)
are dropped, so the test set stays a fair exam.

The teacher is called in batches (10 answers per call by default) to save quota. When the
teacher fails several times in a row, for example because the quota ran out, the command
stops with exit code 75; running it again continues where it stopped.

Usage on the Mac Studio (teacher = Grok through the gateway; ``--codex-url`` and
``--base-url`` pick Codex or an OpenAI-compatible model instead). The shared options,
``--out`` included, go before the stage name::

    python -m lesmots.lexrender.distill --out ~/lexrender-distill \\
        --grok-url http://127.0.0.1:<port>/grokbot run --target 3000
    python -m lesmots.lexrender.distill --out ~/lexrender-distill \\
        --critic-codex-url http://127.0.0.1:<port>/codex natural
    python -m lesmots.lexrender.distill --out ~/lexrender-distill export
    python -m lesmots.lexrender.distill --out ~/lexrender-distill stats
    python -m lesmots.lexrender.distill --out ~/lexrender-distill alarm

``export`` also prints the alarm's flags on stderr: entries in more than 2% of the
examples, or used when offered more than 5x as often as the median entry. A flag is a
reason to look at that entry, and maybe give it a "Not for" note.

Entries with a "Not for" note in the lexicon get it shown to the teacher in the rewrite
prompt (the student's prompt is unchanged), and with ``--angles`` they also get a
"contrast" seed: a text where the phrase looks usable but falls under the note, which
must come back without that phrase.

``--traps N`` adds N hard negatives per seed batch: a text that uses one of an entry's
synonyms in another sense. The student sees the synonym hint and must leave it alone.

The 2026-12 upgrades are each a separate option, off by default, so one run can turn on
one change and be compared with the last on the frozen test v3:

- ``--traps N`` (seed): hard negatives, above.
- ``--floor 2 --cap 8`` (seed, and ``--cap`` on export): coverage per entry.
- ``--implied-strict`` / ``--no-added-words`` (export): stricter checks, see ``check``.
- ``rewrite --sources-from A`` then ``export --agree B``: keep only links both teachers made.
- ``--glosses FILE`` (``glosses`` writes it; export and ``evaluate run`` read it): a short
  meaning per candidate in the student prompt.
- ``--hint-min-sim X`` (export and ``evaluate run``, with ``--embed-model``): synonym
  hints only in the entry's sense; ``evaluate hints`` picks X.

A prompt option (``--glosses``, ``--hint-min-sim``) changes the student's prompt, so the
model must be scored with the same option it was trained with.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import statistics
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from .candidates import DEFAULT_K, CandidateIndex, OllamaEmbedder, content_words, is_common
from .evaluate import (
    _SENTENCE_END_SPLIT,
    CASES,
    HELD_OUT,
    LEXICON,
    Lexicon,
    _protected,
    _sentences,
    drop_common_markers,
    load_cases,
    openai_complete,
)
from .grade import added_words
from .naturalness import (
    CRITIC_SYSTEM,
    add_critic_args,
    critic_prompt,
    make_critic,
    markers,
    parse_verdicts,
)
from .render import MARKER, SYSTEM, _prompt

BATCH = 10
PLAIN_SHARE = 0.2  # answers with no target phrase
MAX_PROMPT_BYTES = 24_000  # Grok's webhook cut a ~31 KB body mid-prompt; stay well under
MAX_FAILURES = 3  # consecutive teacher failures before stopping (exit 75)
NEAR_DUPLICATE = 0.6  # content-word Jaccard with a test case
VALID_SHARE = 0.05
EXIT_RETRY_LATER = 75

# (prompt, system) -> reply
Teacher = Callable[[str, str], str]

STYLES = [
    "a one-line chat reply", "a short status update", "a code review comment",
    "an explanation of a design trade-off", "a reply that includes a short code block",
    "a reply that mentions a URL", "a Markdown bullet list of two or three items",
    "an everyday (non-technical) remark", "an apology or correction", "a short plan",
]

# Multi-angle seeding (``--angles``): each target is seen from three angles instead of one
# dictionary-style paraphrase. Paraphrase test cases barely moved with the one-angle data
# (6 -> 7 of 15), so the seeds describe the situation, add short exchanges, and step down
# from plain to implied wording.
ANGLE_TARGETS = 3  # targets per batch, three texts each
ANGLE_PLAIN = 1  # plus this many texts with no target
LEVELS = ("plain", "indirect", "implied")
CONTRAST = "contrast"  # a seed where an entry's "Not for" case applies: it must stay unused
# Hard negatives (``--traps N``): N texts per batch that use one of an entry's synonyms in
# another sense ("the sponge is *holding* water" is not "retention"). The student prompt
# then shows the synonym hint for that entry, and the right rewrite leaves it unused.
TRAP = "trap"

# The frequency alarm (``alarm``): an entry in more than this share of exported examples,
# or used this many times more often than the median entry when offered, is listed for
# review. "get started with" was in 3.9% of the fix-4 examples and used 32.5% of the times
# it was offered (median 3%), about half of those uses forced.
ALARM_SHARE = 0.02
ALARM_RATE_X = 5.0
ALARM_MIN_OFFERED = 40  # too few offers make the rate noise
# Coverage (``--floor`` / ``--cap``): the 2026-11-19 data linked only 561 of the 763 v17
# entries, while "get started with" was in 63 examples. Seeding fills entries below the
# floor first and skips entries at the cap; export drops examples past the cap.
FLOOR = 2
CAP = 8
DEFINITION_OVERLAP_MAX = 0.5  # share of the definition's key words a seed may reuse

SEED_SYSTEM = "You write realistic, varied example texts for training data. Output JSON only."
REWRITE_SYSTEM = SYSTEM


# --- files ---------------------------------------------------------------------------

def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _append(path: Path, rows: list[dict]) -> None:
    with path.open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _parse_json(reply: str) -> object:
    """The first JSON object or array in a reply (models sometimes add a code fence)."""
    match = re.search(r"[\[{].*[\]}]", reply, re.DOTALL)
    if not match:
        raise ValueError("no JSON in the teacher's reply")
    return json.loads(match.group(0))


# --- guarding the test set -----------------------------------------------------------

class TestGuard:
    def __init__(self, cases_path: Path = CASES, held_out: tuple[Path, ...] = HELD_OUT):
        # the test split, plus every held-out file (test v2 rewrites sentences that
        # cases.jsonl, built from v1, doesn't hold)
        tests = [c for c in load_cases(cases_path) if c["split"] == "test"]
        tests += [c for p in held_out if p.exists() for c in load_cases(p)]
        self.texts = {" ".join(c["text"].split()).lower() for c in tests}
        self.words = [content_words(c["text"]) for c in tests]

    def too_close(self, text: str) -> bool:
        if " ".join(text.split()).lower() in self.texts:
            return True
        words = content_words(text)
        if not words:
            return False
        return any(len(words & w) / len(words | w) >= NEAR_DUPLICATE for w in self.words if w)


# --- stage 1: seed answers -----------------------------------------------------------

def seed_prompt(targets: list, plain: int, rng: random.Random,
                traps: list[tuple] = ()) -> str:
    lines = [
        f"Write {len(targets) + plain + len(traps)} short texts of the kind an AI assistant writes to a "
        "user (1 to 4 sentences each). Vary the topic, tone and form; use these forms: "
        + ", ".join(rng.sample(STYLES, 4)) + ".",
        "",
        ("For each TARGET below, write one text that clearly expresses the target's meaning "
         "in plain, ordinary words, but does NOT use the target phrase itself or an obvious "
         "form of it. Someone who knows the phrase should see that it could replace part "
         "of the text."),
    ]
    for t in targets:
        lines.append(f'- TARGET {t.id}: "{t.phrase}" means: {t.definition[:200]}')
    if plain:
        lines.append(f"Also write {plain} text(s) with no target at all (\"target\": null).")
    lines += trap_lines(list(traps))
    lines += [
        "",
        ('Reply with only a JSON array: [{"target": "<target id or null>", "text": "..."}]'
         + (' (for a TRAP text: {"trap": "<trap id>", "text": "..."})' if traps else "")),
    ]
    return "\n".join(lines)


def angle_seed_prompt(targets: list, plain: int, rng: random.Random,
                      traps: list[tuple] = ()) -> str:
    """Three texts per target, from three angles: plain, indirect and implied wording,
    in a situation where the phrase is used rather than a restated definition. At least
    one of the three is a reply to a short user message, kept as context."""
    lines = [
        f"Write {3 * len(targets) + plain + len(traps)} short texts of the kind an AI "
        "assistant writes to "
        "a user (1 to 4 sentences each). Vary the topic, tone and form; use these forms: "
        + ", ".join(rng.sample(STYLES, 4)) + ".",
        "",
        ("Each TARGET below is a phrase a learner is studying. First picture the situation "
         "in which a fluent speaker would use it (who says it, to whom, and why). Then write "
         "THREE texts for that target, set in such situations, which carry its meaning "
         "without using the phrase itself or an obvious form of it:"),
        '- "plain": the meaning is stated directly in ordinary words.',
        ('- "indirect": the meaning is there, but expressed in other terms '
         "(a nearby word, a softer or stronger version)."),
        ('- "implied": the meaning is only implied by what is said; a reader who knows the '
         "phrase should still see that it fits."),
        ("Do not restate or reuse the wording of the meaning given below: write as people "
         "talk, not as a dictionary does. For at least one of the three, write the text as "
         "the assistant's reply to a short user message, and put that message in \"user\". "
         "Phrases that push back, agree or react work best this way. The reply must still "
         "make sense on its own."),
    ]
    if any(t.not_for for t in targets):
        lines.append(
            '- "contrast" (only for a TARGET with a "not for" note): ONE more text, in a '
            "nearby situation where the phrase looks usable but falls under its \"not for\" "
            "case, so a fluent writer would NOT use it there. Do not use the phrase.")
    for t in targets:
        note = f' Not for: {t.not_for}' if t.not_for else ""
        lines.append(f'- TARGET {t.id}: "{t.phrase}" means: {t.definition[:200]}{note}')
    if plain:
        lines.append(f"Also write {plain} text(s) with no target at all (\"target\": null).")
    lines += trap_lines(list(traps))
    lines += [
        "",
        ('Reply with only a JSON array: [{"target": "<target id or null>", '
         '"level": "plain|indirect|implied|contrast", "user": "<user message or omit>", '
         '"text": "..."}]'
         + (' (for a TRAP text: {"trap": "<trap id>", "text": "..."})' if traps else "")),
    ]
    return "\n".join(lines)


def trap_word(entry, rng: random.Random) -> str:
    """One of the entry's synonyms to set a trap with: a single content word, or a short
    phrase, that is not itself a common word (those are never linked or hinted)."""
    words = [w for w in entry.synonyms if 0 < len(w.split()) <= 3 and not is_common(w)]
    return rng.choice(words) if words else ""


def trap_lines(traps: list[tuple]) -> list[str]:
    """Instructions for the hard-negative texts: each uses the synonym, in a sense where
    the entry's phrase would be wrong."""
    if not traps:
        return []
    lines = [
        "",
        ("For each TRAP below, write ONE more text that uses the given word in a DIFFERENT "
         "sense from the phrase's meaning, so that replacing the word with the phrase would "
         "be wrong or change the facts. Use the word itself (an inflected form is fine), and "
         "do not use the phrase."),
    ]
    for entry, word in traps:
        lines.append(f'- TRAP {entry.id}: the word "{word}" (not in the sense of '
                     f'"{entry.phrase}": {entry.definition[:160]})')
    return lines


def trap_pool(pool: list) -> list:
    return [e for e in pool if trap_word(e, random.Random(e.id))]


def definition_overlap(text: str, definition: str) -> float:
    """Share of the definition's key words (stemmed, stopwords dropped) found in ``text``.
    A seed that reuses most of them is a dictionary copy, not a natural paraphrase."""
    key = content_words(definition)
    return len(key & content_words(text)) / len(key) if len(key) >= 2 else 0.0


def example_links(path: Path) -> Counter:
    """How many examples in an exported ``train``/``valid`` JSONL link each entry."""
    counts: Counter = Counter()
    for ex in _read(path):
        reply = next((m["content"] for m in ex.get("messages", [])
                      if m["role"] == "assistant"), "")
        counts.update({eid for eid, _ in MARKER.findall(reply)})
    return counts


def coverage_counts(out: Path, extra: tuple[Path, ...] = ()) -> Counter:
    """Per entry: examples that already link it (``extra`` exports, e.g. an earlier
    run's train.jsonl) plus the sources in ``out`` that target it."""
    counts: Counter = Counter()
    for path in extra:
        counts += example_links(path)
    counts.update(s["target"] for s in _read(out / "sources.jsonl") if s.get("target"))
    return counts


def pick_targets(pool: list, n: int, rng: random.Random, counts: Counter,
                 floor: int = 0, cap: int = 0) -> list:
    """``n`` targets: entries below ``floor`` first (fewest first, ties at random), then
    any entry below ``cap``. An entry at the cap is never picked."""
    open_ = [e for e in pool if not cap or counts[e.id] < cap]
    rng.shuffle(open_)
    under = sorted((e for e in open_ if counts[e.id] < floor), key=lambda e: counts[e.id])
    picked = under[:n]
    if len(picked) < n:
        rest = [e for e in open_ if e not in picked]
        picked += rest[: n - len(picked)]
    return picked


def linkable(lex: Lexicon) -> list:
    """Entries a seed can target: short, defined, not a common word, and whose own phrase
    the matcher resolves to them. Some can't be linked at all: in v17, "hit a snag"
    resolves to the "blocked on [X] vs. hit a wall / hit a snag" comparison entry, so a
    seed aimed at hit-a-snag is always rejected (13 such entries in v17). With
    ``--floor`` those would be seeded again and again."""
    return [e for e in lex.entries
            if len(e.phrase.split()) <= 8 and e.definition and not is_common(e.phrase)
            and lex.is_phrase(e.id, e.phrase)]


def seed(lex: Lexicon, teacher: Teacher, out: Path, batches: int, guard: TestGuard,
         seed_value: int = 0, angles: bool = False, traps: int = 0, floor: int = 0,
         cap: int = 0, coverage_from: tuple[Path, ...] = ()) -> int:
    """Run ``batches`` more seed batches. Returns the number of answers kept.

    With ``angles`` each batch has fewer targets, three texts each (see
    ``angle_seed_prompt``), and seeds that copy the definition are dropped. ``traps`` adds
    that many hard negatives per batch (see ``TRAP``). With ``floor`` or ``cap`` the
    targets follow coverage (``pick_targets``) instead of a uniform draw."""
    path = out / "sources.jsonl"
    done = {r["batch"] for r in _read(path)}
    # common single words are never linked, so a seed aimed at one is always rejected
    # (139 of the 227 rejections in the 2026-11-19 run)
    pool = linkable(lex)
    trappable = trap_pool(pool) if traps else []
    counts = coverage_counts(out, coverage_from) if (floor or cap) else Counter()
    kept = failures = 0
    batch = 0
    while batches > 0:
        if batch in done:
            batch += 1
            continue
        rng = random.Random(f"{seed_value}-{batch}")
        plain = ANGLE_PLAIN if angles else round(BATCH * PLAIN_SHARE)
        n = ANGLE_TARGETS if angles else BATCH - plain
        targets = (pick_targets(pool, n, rng, counts, floor, cap) if (floor or cap)
                   else rng.sample(pool, n))
        # a separate generator, so adding traps leaves the batch's targets as they were
        trap_rng = random.Random(f"{seed_value}-{batch}-trap")
        trap_set = [(e, trap_word(e, trap_rng))
                    for e in trap_rng.sample(trappable, min(traps, len(trappable)))]
        prompt = (angle_seed_prompt(targets, plain, rng, trap_set) if angles
                  else seed_prompt(targets, plain, rng, trap_set))
        try:
            items = _parse_json(teacher(prompt, SEED_SYSTEM))
            failures = 0
        except Exception as exc:  # a failed call or a reply that isn't JSON
            failures += 1
            print(f"seed batch {batch}: {type(exc).__name__}: {exc}", file=sys.stderr)
            if failures >= MAX_FAILURES:
                raise SystemExit(EXIT_RETRY_LATER) from exc
            continue
        rows = []
        wanted = {t.id: t for t in targets}
        trapped = {e.id for e, _ in trap_set}
        for i, item in enumerate(items if isinstance(items, list) else []):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            trap = item.get("trap") or None
            if trap:
                if (trap in trapped and text and not guard.too_close(text)
                        and not lex.is_phrase(trap, text)
                        # the trap only teaches something if the student sees the hint
                        and any(h.entry_id == trap and h.kind == "synonym"
                                for h in lex.matcher.find(text))):
                    rows.append({"id": f"s{batch:04d}-{i:02d}", "batch": batch,
                                 "target": None, "trap": trap, "text": text})
                continue
            target = item.get("target") or None
            if not text or (target and target not in wanted) or guard.too_close(text):
                continue
            if target and lex.is_phrase(target, text):
                continue  # the teacher used the phrase it was asked to avoid
            row = {"id": f"s{batch:04d}-{i:02d}", "batch": batch, "target": target,
                   "text": text}
            contrast = (angles and target and item.get("level") == CONTRAST
                        and wanted[target].not_for)
            if contrast:
                # the phrase must NOT be used here: no target, and export rejects a rewrite
                # that links this entry
                row["target"], row["contrast"] = None, target
            if angles:
                if not contrast and target and (
                        definition_overlap(text, wanted[target].definition)
                        > DEFINITION_OVERLAP_MAX):
                    continue  # a dictionary copy, not a natural paraphrase
                user = str(item.get("user") or "").strip()
                if user and guard.too_close(user):
                    continue
                row["level"] = (CONTRAST if contrast else
                                item.get("level") if item.get("level") in LEVELS else None)
                if user:
                    row["user"] = user
            rows.append(row)
        if not rows:  # still mark the batch done so it isn't retried forever
            rows = [{"id": f"s{batch:04d}-empty", "batch": batch, "target": None,
                     "text": "", "empty": True}]
        _append(path, rows)
        counts.update({r["target"] for r in rows if r.get("target")})
        kept += sum(1 for r in rows if r["text"])
        batches -= 1
        batch += 1
    return kept


# --- stage 2: rewrites ---------------------------------------------------------------

def candidates_for(index: CandidateIndex, lex: Lexicon, source: dict, k: int) -> list:
    chosen = index.select(source["text"], k)
    # a contrast seed offers its entry too, so the student learns to leave it unused
    target = source.get("target") or source.get("contrast") or source.get("trap")
    # a common single word is never linked, so it never goes on the list, even as a target
    if (target and target in lex.by_id and not is_common(lex.by_id[target].phrase)
            and all(e.id != target for e in chosen)):
        # put the target at a random (but repeatable) position: always appending it would
        # teach the student "the answer is often last", which never holds in production
        chosen = list(chosen[: k - 1])
        pos = random.Random(source.get("id") or source["text"]).randrange(len(chosen) + 1)
        chosen.insert(pos, lex.by_id[target])
    return chosen


def student_prompt(lex: Lexicon, text: str, candidates: list,
                   glosses: dict[str, str] | None = None,
                   index: CandidateIndex | None = None, hint_min: float = 0.0) -> str:
    """Exactly the prompt the student model gets: the render prompt over the candidates,
    with each candidate's short meaning when ``glosses`` is given (``--glosses``).

    With ``hint_min`` (``--hint-min-sim``), a synonym hint is shown only when the sentence
    around the word is that close in meaning to the entry (``index`` must have an
    embedder): "holding -> retention" for a sponge full of water is a hint to a wrong
    answer."""
    ids = {e.id for e in candidates}
    hits = [h for h in lex.matcher.find(text) if h.kind == "synonym" and h.entry_id in ids]
    if hint_min and hits:
        if index is None:
            raise ValueError("--hint-min-sim needs the candidate index and an embedder")
        sims = index.hint_similarity(text, hits)
        hits = [h for h, sim in zip(hits, sims) if sim is None or sim >= hint_min]
    return _prompt(text, candidates, hits, glosses)


# --- glosses: a short meaning per candidate ------------------------------------------

GLOSS_SYSTEM = "You write very short dictionary glosses. Output JSON only."
GLOSS_BATCH = 40
GLOSS_MAX_WORDS = 10  # asked for about 8; a little over is fine, a sentence is not


def gloss_prompt(entries: list) -> str:
    lines = [
        ("For each lexicon entry below, write a gloss: what it means, in at most 8 plain "
         "words, so a reader can tell it apart from nearby entries. Do not repeat the "
         "phrase itself, and give no example."),
        "",
    ]
    lines += [f'- {e.id}: "{e.phrase}" means: {e.definition[:240]}' for e in entries]
    lines += ["", 'Reply with only a JSON object: {"<entry id>": "<gloss>", ...}']
    return "\n".join(lines)


def load_glosses(path: Path | None) -> dict[str, str] | None:
    if path is None:
        return None
    return json.loads(path.expanduser().read_text())


def write_glosses(lex: Lexicon, teacher: Teacher, path: Path) -> int:
    """Ask the teacher for a gloss of every entry that can be a candidate. Resumable: the
    file is rewritten after each batch, and entries already glossed are skipped. Returns
    the number of entries still without a gloss."""
    glosses: dict[str, str] = json.loads(path.read_text()) if path.exists() else {}
    todo = [e for e in lex.entries if e.id not in glosses and e.definition
            and len(e.phrase.split()) <= 8 and not is_common(e.phrase)]
    failures = 0
    for i in range(0, len(todo), GLOSS_BATCH):
        batch = todo[i:i + GLOSS_BATCH]
        try:
            reply = _parse_json(teacher(gloss_prompt(batch), GLOSS_SYSTEM))
            failures = 0
        except Exception as exc:
            failures += 1
            print(f"gloss batch at {batch[0].id}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            if failures >= MAX_FAILURES:
                raise SystemExit(EXIT_RETRY_LATER) from exc
            continue
        for e in batch:
            gloss = " ".join(str((reply or {}).get(e.id) or "").split()).rstrip(".")
            if gloss and len(gloss.split()) <= GLOSS_MAX_WORDS:
                glosses[e.id] = gloss
        path.write_text(json.dumps(glosses, indent=1, ensure_ascii=False, sort_keys=True))
    return sum(1 for e in todo if e.id not in glosses)


# Added to the teacher's rewrite instructions with ``--eager``. Only the teacher sees it:
# the exported examples keep the plain student prompt. On the 300-source pilot it took
# Codex from 1.10 to 1.34 phrases per kept answer, with the same number of answers kept.
EAGER_NUDGE = (
    "Be eager: the reader is learning these phrases, so use every offered phrase that fits "
    "grammatically and keeps the meaning. Aim for two or more phrases per answer when they "
    "fit. An answer with no phrase is a failure unless truly none fits: rewrite the "
    "sentence around a phrase rather than skipping it.")


def rewrite_prompt(lex: Lexicon, items: list[tuple[dict, list]], eager: bool = False) -> str:
    parts = [
        ("Rewrite each ANSWER below with the reader's lexicon, following these rules. The "
        "reader is learning these phrases, so use as many from that answer's LEXICON as "
        "fit: whenever one can replace the wording grammatically and keep the meaning, use "
        "it. Most answers have at least one phrase that fits, often several: look for each one "
        "before deciding an answer has none. Never use one that changes the meaning or the "
        "facts. Inflect phrases to fit "
        "(\"fall back to\" may become \"fell back to\"). Mark every phrase you used as "
        "{{entry-id|the words as they appear}}, where the marked words are the phrase "
        "itself; rewrite the sentence around the phrase rather than marking the original "
        "words. Keep everything else exactly as it is: unchanged sentences stay word for "
        "word, and code blocks, inline code, URLs and Markdown never change. Use only "
        "entries from that answer's own LEXICON. A phrase must also be one a fluent writer "
        "would choose there anyway; never squeeze one in only to use it, and never use an "
        "entry in a case its \"(not for: ...)\" note excludes."),
        *([EAGER_NUDGE] if eager else []),
        "",
        'Reply with only a JSON object: {"<answer id>": "<rewritten answer>", ...}',
    ]
    for source, cands in items:
        # teacher only: the student's prompt has no notes, as in serving
        index = "\n".join(f"{e.id} | {e.phrase}"
                          + (f" (not for: {e.not_for})" if e.not_for else "") for e in cands)
        parts += ["", f"=== ANSWER {source['id']} ===", "LEXICON (id | phrase):", index]
        if source.get("user"):
            # context for the teacher only: the student is trained and served on the reply
            parts += ["CONTEXT (the user's message; do not rewrite or return it):",
                      source["user"]]
        parts += ["ANSWER:", source["text"]]
    return "\n".join(parts)


def _batches(lex: Lexicon, items: list[tuple[dict, list]], size: int,
             max_bytes: int, eager: bool = False) -> list[list[tuple[dict, list]]]:
    """Up to ``size`` answers per call, fewer when the prompt would pass ``max_bytes``
    (0 = no byte limit). An answer too long for the limit on its own still goes alone."""
    out: list[list[tuple[dict, list]]] = []
    current: list[tuple[dict, list]] = []
    for item in items:
        trial = current + [item]
        too_big = max_bytes and len(rewrite_prompt(lex, trial, eager).encode()) > max_bytes
        if current and (len(trial) > size or too_big):
            out.append(current)
            trial = [item]
        current = trial
    if current:
        out.append(current)
    return out


def rewrite(lex: Lexicon, index: CandidateIndex, teacher: Teacher, out: Path,
            limit: int = 0, k: int = DEFAULT_K, max_bytes: int = 0, workers: int = 1,
            eager: bool = False, sources_from: Path | None = None) -> int:
    """Rewrite sources that have no rewrite yet. Returns how many were rewritten.

    ``workers`` teacher calls run at once (the grokbot gateway has 3 Grok workers).
    Results are appended as each call finishes, so a restart skips what is done.
    ``sources_from`` reads another folder's sources (a second teacher on the same answers,
    for ``export --agree``); they are copied into ``out`` once, so export finds them.
    """
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    path = out / "rewrites.jsonl"
    if sources_from is not None and not (out / "sources.jsonl").exists():
        (out / "sources.jsonl").write_text((sources_from / "sources.jsonl").read_text())
    done = {r["id"] for r in _read(path)}
    todo = [s for s in _read(out / "sources.jsonl") if s["text"] and s["id"] not in done]
    if limit:
        todo = todo[:limit]
    items = [(s, candidates_for(index, lex, s, k)) for s in todo]
    batches = iter(_batches(lex, items, BATCH, max_bytes, eager))
    written = failures = 0

    def call(batch):
        return _parse_json(teacher(rewrite_prompt(lex, batch, eager), REWRITE_SYSTEM))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        running = {}
        for batch in batches:
            running[pool.submit(call, batch)] = batch
            if len(running) >= max(1, workers):
                break
        while running:
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                batch = running.pop(future)
                try:
                    reply = future.result()
                    failures = 0
                except Exception as exc:
                    failures += 1
                    print(f"rewrite batch at {batch[0][0]['id']}: {type(exc).__name__}: "
                          f"{exc}", file=sys.stderr)
                    if failures >= MAX_FAILURES:
                        for f in running:
                            f.cancel()
                        raise SystemExit(EXIT_RETRY_LATER) from exc
                else:
                    rows = []
                    for source, cands in batch:
                        text = reply.get(source["id"]) if isinstance(reply, dict) else None
                        rows.append({"id": source["id"],
                                     "rewrite": text if isinstance(text, str) else "",
                                     "candidates": [e.id for e in cands]})
                    _append(path, rows)
                    written += len(rows)
                nxt = next(batches, None)
                if nxt is not None:
                    running[pool.submit(call, nxt)] = nxt
    return written


# --- stage 2b: the naturalness pass --------------------------------------------------

def natural(lex: Lexicon, critic: Teacher, out: Path, limit: int = 0, size: int = BATCH,
            max_bytes: int = MAX_PROMPT_BYTES) -> int:
    """Ask ``critic`` which phrases in each rewrite are forced, and get the rewrite back
    with those undone. Results go to ``natural.jsonl`` (``id``, ``forced`` entry ids,
    ``rewrite`` or None when nothing was forced); ``export`` uses them. Resumable."""
    path = out / "natural.jsonl"
    done = {r["id"] for r in _read(path)}
    sources = {s["id"]: s for s in _read(out / "sources.jsonl") if s["text"]}
    todo = []
    for row in _read(out / "rewrites.jsonl"):
        reply = _clean_reply(lex, row)
        if row["id"] in done or row["id"] not in sources or not markers(reply):
            continue
        todo.append((row["id"], sources[row["id"]]["text"], reply))
    if limit:
        todo = todo[:limit]
    batches: list[list] = []
    for item in todo:  # up to ``size`` items per call, fewer above ``max_bytes``
        trial = (batches[-1] + [item]) if batches else [item]
        too_big = max_bytes and len(critic_prompt(lex, trial, True).encode()) > max_bytes
        if batches and len(trial) <= size and not too_big:
            batches[-1] = trial
        else:
            batches.append([item])
    written = failures = 0
    for batch in batches:
        try:
            verdicts = parse_verdicts(
                critic(critic_prompt(lex, batch, restore=True), CRITIC_SYSTEM), batch)
            failures = 0
        except Exception as exc:
            failures += 1
            print(f"natural batch at {batch[0][0]}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            if failures >= MAX_FAILURES:
                raise SystemExit(EXIT_RETRY_LATER) from exc
            continue
        rows = [{"id": item_id, "forced": verdicts[item_id]["forced"],
                 "rewrite": verdicts[item_id]["rewrite"] if verdicts[item_id]["forced"]
                 else None}
                for item_id, _, _ in batch]
        _append(path, rows)
        written += len(rows)
    return written


# --- stage 3: check and export -------------------------------------------------------

def repair_markers(lex: Lexicon, reply: str, offered: set[str]) -> str:
    """Fix a marker whose words are right but whose id is slightly off: a teacher that
    writes ``{{rectify|rectified}}`` meant the offered entry ``rectified``. The words
    must be exactly one offered entry's phrase in some form, so nothing new is linked."""
    def fix(m: re.Match) -> str:
        eid, words = m.group(1), m.group(2)
        if eid in offered and lex.is_phrase(eid, words):
            return m.group(0)
        hits = [h for h in lex.matcher.find(words) if h.kind == "phrase"
                and h.start == 0 and h.end == len(words) and h.entry_id in offered]
        return "{{" + hits[0].entry_id + "|" + words + "}}" if hits else m.group(0)
    return MARKER.sub(fix, reply)


def _clean_reply(lex: Lexicon, rewrite_row: dict) -> str:
    reply = drop_common_markers(lex, (rewrite_row.get("rewrite") or "").strip())
    return repair_markers(lex, reply, set(rewrite_row["candidates"]))


def check(lex: Lexicon, source: dict, rewrite_row: dict, *, implied_strict: bool = False,
          no_added_words: bool = False) -> tuple[bool, str]:
    """Structural checks only: they can't tell a natural phrase from a forced one (the
    ``natural`` stage does that). A row the naturalness pass rewrote carries ``forced``:
    its forced phrases must be gone, and it may end with no phrase at all.

    Two stricter rules, from the fix-4 review (2026-11-28), where every broken case was an
    invented or swapped phrase:

    - ``implied_strict``: an "implied" seed links its own target or nothing. In fix 4 only
      46% of them linked the target, yet 98% linked something: the teacher squeezed in
      whatever was offered.
    - ``no_added_words``: outside the markers, the rewrite may not bring in content words
      the answer didn't have (the graded scorer's "unverified" rule, ``grade.added_words``).
      A marked sentence may change, but only by the phrase itself."""
    text = source["text"]
    reply = _clean_reply(lex, rewrite_row)
    if not reply:
        return False, "empty"
    offered = set(rewrite_row["candidates"])
    found = MARKER.findall(reply)
    for eid, words in found:
        if eid not in offered or not lex.is_phrase(eid, words):
            return False, f"bad marker {eid}|{words}"
    plain = MARKER.sub(lambda m: m.group(2), reply)
    if not all(span in plain for span in _protected(text)):
        return False, "protected text changed"
    original = set(_sentences(text, colons=False))
    if any(not MARKER.search(s) and s not in original
           for s in _sentences(reply, colons=False)):
        return False, "unmarked sentence changed"
    if not 0.6 <= len(plain) / max(1, len(text)) <= 1.8:
        return False, "length changed too much"
    used = {eid for eid, _ in found}
    if source.get("contrast") in used:
        return False, f"used the contrast entry {source['contrast']}"
    if source.get("trap") in used:
        return False, f"fell for the trap {source['trap']}"
    forced = set(rewrite_row.get("forced") or [])
    if forced & used and rewrite_row.get("natural"):
        return False, "forced phrase still there"
    implied = implied_strict and source.get("level") == "implied"
    if implied and used - {source.get("target")}:
        return False, "implied seed linked another entry"
    if no_added_words:
        added = added_words(text, reply)
        if added:
            return False, "added words: " + ", ".join(added[:5])
    if source.get("target") and not found and not forced and not implied:
        return False, "no phrase used"
    return True, ""


def valid_links(lex: Lexicon, row: dict) -> set[str]:
    """The entries a rewrite links with a valid marker (an offered entry, its phrase)."""
    offered = set(row.get("candidates") or [])
    return {eid for eid, words in MARKER.findall(_clean_reply(lex, row))
            if eid in offered and lex.is_phrase(eid, words)}


def strip_links(reply: str, text: str, keep: set[str]) -> str | None:
    """``reply`` with every sentence that links an entry outside ``keep`` put back as the
    answer's own sentence. Sentences are matched by position, so this needs the same
    number of sentences in both; None when it can't be done (a different count, or one
    sentence linking a kept entry and a dropped one)."""
    pieces = [p for p in _SENTENCE_END_SPLIT.split(reply) if p and p.strip()]
    originals = [p for p in _SENTENCE_END_SPLIT.split(text) if p and p.strip()]
    if len(pieces) != len(originals):
        return None
    for piece, original in zip(pieces, originals):
        ids = {eid for eid, _ in MARKER.findall(piece)}
        if ids - keep:
            if ids & keep:
                return None
            reply = reply.replace(piece, original, 1)
    return reply


def agree(lex: Lexicon, source: dict, a: dict, b: dict | None,
          **strict: bool) -> tuple[dict | None, str]:
    """Two teachers' rewrites of one answer -> one rewrite that links only the entries
    both linked, or None and why. Tries, in turn: teacher A's rewrite as it is, teacher
    B's, and A's with the sentences of the other links put back."""
    if b is None:
        return None, "no second opinion"
    agreed = valid_links(lex, a) & valid_links(lex, b)
    for row in (a, b):
        if valid_links(lex, row) == agreed and check(lex, source, row, **strict)[0]:
            return row, ""
    stripped = strip_links(_clean_reply(lex, a), source["text"], agreed)
    if stripped is not None:
        row = {**a, "rewrite": stripped}
        ok, why = check(lex, source, row, **strict)
        return (row, "") if ok else (None, f"teachers disagree ({why})")
    return None, "teachers disagree"


def export(lex: Lexicon, out: Path, cap: int = 0, agree_with: Path | None = None,
           glosses: dict[str, str] | None = None, index: CandidateIndex | None = None,
           hint_min: float = 0.0, **strict: bool) -> dict:
    """Check every rewrite and write the examples. With ``cap``, an example is dropped
    when an entry it links is already in ``cap`` kept examples; examples are taken in a
    fixed hashed order, so the choice doesn't depend on the order of the files.
    ``strict`` passes ``implied_strict`` / ``no_added_words`` on to :func:`check`.

    ``agree_with`` is a second teacher's folder holding its rewrites of the same sources
    (``rewrite --sources-from``): only the links both teachers made are kept (``agree``).
    ``glosses`` puts each candidate's short meaning in the student prompt, and
    ``hint_min`` drops synonym hints in another sense (see :func:`student_prompt`).
    """
    sources = {s["id"]: s for s in _read(out / "sources.jsonl") if s["text"]}
    naturals = {r["id"]: r for r in _read(out / "natural.jsonl")}
    passed, train, valid, rejected = [], [], [], []
    seen: set[str] = set()
    second = ({r["id"]: r for r in _read(agree_with / "rewrites.jsonl")}
              if agree_with else None)
    for row in _read(out / "rewrites.jsonl"):
        nat = naturals.get(row["id"])
        if nat and nat.get("forced"):
            if not nat.get("rewrite"):
                rejected.append({"id": row["id"], "why": "forced phrase, not restored",
                                 "rewrite": row.get("rewrite")})
                continue
            row = {**row, "rewrite": nat["rewrite"], "forced": nat["forced"], "natural": True}
        source = sources.get(row["id"])
        if source is None or source["text"] in seen:
            continue
        if second is not None:
            agreed, why = agree(lex, source, row, second.get(row["id"]), **strict)
            ok = agreed is not None
            row = agreed or row
        else:
            ok, why = check(lex, source, row, **strict)
        if not ok:
            rejected.append({"id": row["id"], "why": why, "rewrite": row.get("rewrite")})
            continue
        seen.add(source["text"])
        passed.append((row, source))
    linked: Counter = Counter()
    for row, source in sorted(passed, key=lambda p: hashlib.sha256(
            p[0]["id"].encode()).hexdigest()) if cap else passed:
        reply = _clean_reply(lex, row)
        used = {eid for eid, _ in MARKER.findall(reply)}
        if cap and any(linked[eid] >= cap for eid in used):
            rejected.append({"id": row["id"], "why": "entry over the cap",
                             "rewrite": row.get("rewrite")})
            continue
        linked.update(used)
        cands = [lex.by_id[i] for i in row["candidates"] if i in lex.by_id]
        example = {"messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": student_prompt(lex, source["text"], cands,
                                                       glosses, index, hint_min)},
            {"role": "assistant", "content": reply},
        ]}
        bucket = hashlib.sha256(row["id"].encode()).digest()[0] / 256
        (valid if bucket < VALID_SHARE else train).append(example)
    for name, rows in (("train", train), ("valid", valid), ("rejected", rejected)):
        (out / f"{name}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    pool = linkable(lex)
    return {"train": len(train), "valid": len(valid), "rejected": len(rejected),
            "entries_linked": sum(1 for e in pool if linked[e.id]),
            "entries_below_floor": sum(1 for e in pool if linked[e.id] < FLOOR),
            "most_linked": linked.most_common(3)}


def stats(out: Path) -> dict:
    sources = [s for s in _read(out / "sources.jsonl") if s["text"]]
    rewrites = _read(out / "rewrites.jsonl")
    return {"sources": len(sources),
            "with_target": sum(1 for s in sources if s.get("target")),
            "rewritten": len(rewrites),
            "train": len(_read(out / "train.jsonl")),
            "valid": len(_read(out / "valid.jsonl")),
            "rejected": len(_read(out / "rejected.jsonl"))}


def alarm(lex: Lexicon, out: Path) -> dict:
    """Flag entries the data overuses, the usual sign of a forced phrase: one in more than
    ``ALARM_SHARE`` of exported examples, or one used when offered ``ALARM_RATE_X`` times
    more often than the median entry (among entries offered ``ALARM_MIN_OFFERED`` times
    or more). A flag is a reason to look, not a verdict: the reader decides each entry's
    "Not for" note."""
    examples = _read(out / "train.jsonl") + _read(out / "valid.jsonl")
    in_examples: Counter = Counter()
    for ex in examples:
        reply = next((m["content"] for m in ex["messages"] if m["role"] == "assistant"), "")
        in_examples.update({eid for eid, _ in markers(reply)})
    offered: Counter = Counter()
    used: Counter = Counter()
    for row in _read(out / "rewrites.jsonl"):
        offered.update(set(row.get("candidates") or []))
        used.update({eid for eid, _ in markers(_clean_reply(lex, row))})
    rates = {eid: used[eid] / n for eid, n in offered.items() if n >= ALARM_MIN_OFFERED}
    median = statistics.median(rates.values()) if rates else 0.0
    flagged = []
    for eid in sorted(set(in_examples) | set(rates)):
        share = in_examples[eid] / len(examples) if examples else 0.0
        rate = rates.get(eid)
        why = []
        if share > ALARM_SHARE:
            why.append(f"in {share:.1%} of examples")
        if rate is not None and median and rate > ALARM_RATE_X * median:
            why.append(f"used {rate:.0%} of the times offered (median {median:.0%})")
        if why:
            entry = lex.by_id.get(eid)
            flagged.append({"id": eid, "phrase": entry.phrase if entry else eid,
                            "share": round(share, 4), "used": used[eid],
                            "offered": offered[eid], "why": "; ".join(why),
                            "has_not_for": bool(entry and entry.not_for)})
    flagged.sort(key=lambda f: (-f["share"], -f["used"] / max(1, f["offered"])))
    return {"examples": len(examples), "median_rate": round(median, 4), "flagged": flagged}


# --- command line --------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def grok_complete(base_url: str, timeout: float = 1800.0, poll: float = 5.0,
                  http=None, sleep=None, clock=None) -> Teacher:
    """Grok through the grokbot gateway: POST ``{base}/v1/runs`` with ``{prompt}``, then
    poll ``GET {base}/v1/runs/{run_id}`` until Grok posts its result back.

    Grok runs in its desktop app and has no "waiting" status: a run stays ``running``
    until the result callback arrives, and the gateway marks it ``timed_out`` after 30
    minutes. Stray control characters in the output are removed, since they would break
    the JSONL files.
    """
    import time
    import urllib.parse

    from .codex import FINAL, _http

    http = http or _http
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    base = base_url.rstrip("/")

    def complete(prompt: str, system: str) -> str:
        try:
            return once(prompt, system)
        except Exception as first:  # one retry: a truncated webhook body usually goes
            print(f"Grok run failed, retrying once: {first}", file=sys.stderr)  # through
            return once(prompt, system)

    def once(prompt: str, system: str) -> str:
        run = http("POST", f"{base}/v1/runs", {"prompt": f"{system}\n\n{prompt}"})
        run_id = run.get("run_id")
        if not run_id:
            raise RuntimeError(f"no run_id in the Grok submit response: {run}")
        url = f"{base}/v1/runs/{urllib.parse.quote(str(run_id), safe='')}"
        deadline = clock() + timeout
        status = run.get("status", "")
        while status not in FINAL:
            if clock() >= deadline:
                raise RuntimeError(f"Grok run {run_id} still {status or 'pending'} "
                                   f"after {timeout:.0f}s")
            sleep(poll)
            run = http("GET", url, None)
            status = run.get("status", "")
        output = run.get("final_output")
        if status != "completed" or not output:
            raise RuntimeError(f"Grok run {run_id} {status} with "
                               f"{'no output' if not output else 'output'}")
        return _CONTROL.sub("", str(output))

    return complete


def _teacher(args: argparse.Namespace) -> Teacher:
    if args.grok_url:
        return grok_complete(args.grok_url, timeout=max(args.timeout, 1800.0))
    if args.codex_url:
        from .codex import CodexConfig, codex_complete

        complete = codex_complete(CodexConfig(
            base_url=args.codex_url.rstrip("/"), users=frozenset({"*"}), model=args.model,
            effort=args.effort, timeout=args.timeout, fresh=True))
        return lambda prompt, system: complete(prompt, system, 4000)
    if args.base_url:
        return openai_complete(args.base_url, args.model, args.api_key, args.timeout)
    raise SystemExit("give --grok-url (Grok gateway), --codex-url (Codex gateway) "
                     "or --base-url (OpenAI-compatible)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lesmots.lexrender.distill",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True, help="working folder")
    ap.add_argument("--lexicon", type=Path, default=LEXICON)
    ap.add_argument("--k", type=int, default=DEFAULT_K, help="candidates per answer")
    ap.add_argument("--embed-model", default="",
                    help="Ollama embedding model for candidates, e.g. nomic-embed-text")
    ap.add_argument("--ollama", default="http://127.0.0.1:11434")
    ap.add_argument("--grok-url", default="", help="Grok gateway base, e.g. .../grokbot")
    ap.add_argument("--codex-url", default="", help="Codex gateway base, e.g. .../codex")
    ap.add_argument("--base-url", default="", help="or an OpenAI-compatible endpoint")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--model", default="gpt-6.1-sol")
    ap.add_argument("--effort", default="low")
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--eager", action="store_true",
                    help="add the eagerness nudge to the teacher's rewrite instructions")
    ap.add_argument("--angles", action="store_true",
                    help="multi-angle seeding: three texts per target (plain, indirect, "
                         "implied), some as replies to a user message")
    ap.add_argument("--traps", type=int, default=0,
                    help="hard negatives per seed batch: texts using an entry's synonym in "
                         "another sense, which must come back without that entry")
    ap.add_argument("--floor", type=int, default=0,
                    help=f"seed entries with fewer than this many examples first (e.g. {FLOOR})")
    ap.add_argument("--cap", type=int, default=0,
                    help=f"never seed an entry with this many examples, and drop exported "
                         f"examples past it (e.g. {CAP})")
    ap.add_argument("--coverage-from", type=Path, action="append", default=[],
                    help="exported JSONL whose links count toward --floor/--cap (repeatable)")
    ap.add_argument("--implied-strict", action="store_true",
                    help="export: an implied seed links its target or nothing")
    ap.add_argument("--no-added-words", action="store_true",
                    help="export: reject rewrites that add content words outside markers")
    ap.add_argument("--glosses", type=Path, default=None,
                    help="JSON of entry id -> short meaning, shown in the student prompt "
                         "(export; evaluate run takes the same file); the glosses stage "
                         "writes it")
    ap.add_argument("--hint-min-sim", type=float, default=0.0,
                    help="export: show a synonym hint only when its sentence is this close "
                         "to the entry (cosine, needs --embed-model; calibrate with "
                         "evaluate hints). evaluate run takes the same option")
    ap.add_argument("--max-prompt-bytes", type=int, default=MAX_PROMPT_BYTES,
                    help="split rewrite batches above this size (0 = no limit)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("seed", help="stage 1: write source answers")
    p.add_argument("--batches", type=int, default=10)
    p = sub.add_parser("rewrite", help="stage 2: rewrite source answers")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--workers", type=int, default=1, help="teacher calls at once")
    p.add_argument("--sources-from", type=Path, default=None,
                   help="rewrite another folder's sources (a second teacher, for "
                        "export --agree)")
    p = sub.add_parser("run", help="stages 1 and 2 in turn until --target sources exist")
    p.add_argument("--target", type=int, default=3000)
    p = sub.add_parser("export", help="stage 3: check rewrites, write train/valid JSONL")
    p.add_argument("--agree", type=Path, default=None,
                   help="a second teacher's folder: keep only links both teachers made")
    sub.add_parser("stats", help="counts so far")
    p = sub.add_parser("natural", help="stage 2b: undo forced phrases (the critic is "
                                       "--critic-*, or the teacher if none is given)")
    p.add_argument("--limit", type=int, default=0)
    sub.add_parser("alarm", help="entries the data overuses (likely forced phrases)")
    sub.add_parser("glosses", help="the teacher writes a short meaning per entry into "
                                   "--glosses")
    add_critic_args(ap)
    args = ap.parse_args(argv)

    args.out = args.out.expanduser()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.cmd == "stats":
        print(json.dumps(stats(args.out), indent=2))
        return 0
    lex = Lexicon.load(args.lexicon)

    def embed_index() -> CandidateIndex:
        embed = (OllamaEmbedder(args.ollama, args.embed_model, args.out / "cache")
                 if args.embed_model else None)
        return CandidateIndex(lex.entries, lex.matcher, embed)

    if args.cmd == "export":
        print(json.dumps(export(lex, args.out, args.cap, args.agree,
                                load_glosses(args.glosses),
                                embed_index() if args.hint_min_sim else None,
                                args.hint_min_sim, implied_strict=args.implied_strict,
                                no_added_words=args.no_added_words), indent=2))
        report = alarm(lex, args.out)
        for flag in report["flagged"]:
            print(f"alarm: {flag['phrase']} ({flag['id']}): {flag['why']}", file=sys.stderr)
        return 0
    if args.cmd == "alarm":
        print(json.dumps(alarm(lex, args.out), indent=2))
        return 0
    if args.cmd == "glosses":
        if args.glosses is None:
            raise SystemExit("give --glosses FILE to write to")
        missing = write_glosses(lex, _teacher(args), args.glosses.expanduser())
        print(f"glosses in {args.glosses}; {missing} entries still without one")
        return 0 if not missing else EXIT_RETRY_LATER
    if args.cmd == "natural":
        critic = make_critic(args) or _teacher(args)
        print(f"checked {natural(lex, critic, args.out, args.limit)} rewrites")
        return 0

    index = embed_index()
    teacher = _teacher(args)
    guard = TestGuard()
    if args.cmd == "seed":
        kept = seed(lex, teacher, args.out, args.batches, guard, angles=args.angles,
                    traps=args.traps, floor=args.floor, cap=args.cap,
                    coverage_from=tuple(args.coverage_from))
        print(f"kept {kept} answers")
    elif args.cmd == "rewrite":
        count = rewrite(lex, index, teacher, args.out, args.limit, args.k,
                        args.max_prompt_bytes, args.workers, args.eager,
                        args.sources_from and args.sources_from.expanduser())
        print(f"rewrote {count}")
    else:
        idle = 0
        while stats(args.out)["sources"] < args.target and idle < 3:
            kept = seed(lex, teacher, args.out, 5, guard, angles=args.angles,
                        traps=args.traps, floor=args.floor, cap=args.cap,
                        coverage_from=tuple(args.coverage_from))
            rewrite(lex, index, teacher, args.out, 0, args.k, args.max_prompt_bytes,
                    eager=args.eager)
            idle = 0 if kept else idle + 1  # a teacher that returns nothing usable: stop
        rewrite(lex, index, teacher, args.out, 0, args.k, args.max_prompt_bytes,
                eager=args.eager)
        print(json.dumps(export(lex, args.out, args.cap, None, load_glosses(args.glosses),
                                index if args.hint_min_sim else None, args.hint_min_sim,
                                implied_strict=args.implied_strict,
                                no_added_words=args.no_added_words), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
