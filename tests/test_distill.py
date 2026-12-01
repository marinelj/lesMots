"""Distillation pipeline with a fake teacher: seed -> rewrite -> check -> export."""

import json

import pytest

from lesmots.lexrender import distill
from lesmots.lexrender.candidates import CandidateIndex
from lesmots.lexrender.evaluate import Lexicon


@pytest.fixture(scope="module")
def lex():
    return Lexicon.load()


@pytest.fixture(scope="module")
def index(lex):
    return CandidateIndex(lex.entries, lex.matcher)


def fake_teacher(seed_reply, rewrite_fn):
    """Answers seed prompts with ``seed_reply`` and rewrite prompts via ``rewrite_fn``."""
    def teacher(prompt, system):
        if system == distill.SEED_SYSTEM:
            return "```json\n" + json.dumps(seed_reply) + "\n```"
        ids = [line.split()[2] for line in prompt.splitlines() if line.startswith("=== ANSWER")]
        return json.dumps({i: rewrite_fn(i) for i in ids})
    return teacher


def test_candidates_keep_the_target_and_matcher_hits(lex, index):
    source = {"text": "If the cache is down, we use the database instead.",
              "target": "fall-back-to"}
    cands = distill.candidates_for(index, lex, source, 20)
    assert len(cands) == 20
    assert "fall-back-to" in [e.id for e in cands]
    hits = [e.id for e in index.select("We fell back to the cache.", 20)]
    assert hits[0] == "fall-back-to"


def test_pipeline_keeps_good_rewrites_and_rejects_bad_ones(lex, index, tmp_path):
    seed_reply = [
        {"target": "fall-back-to", "text": "If the cache is down, we use the database instead."},
        {"target": "fall-back-to", "text": "We fall back to the database."},  # uses phrase
        {"target": None, "text": "Run `make test` before pushing. Thanks."},
        {"target": "not-offered", "text": "Some other text."},  # not a target it was given
    ]
    # seed_prompt picks its targets at random; make every batch target fall-back-to
    pool = [lex.by_id["fall-back-to"]] * 50
    orig = distill.random.Random.sample
    distill.random.Random.sample = lambda self, seq, n: (pool[:n] if seq and hasattr(
        seq[0], "phrase") else orig(self, seq, n))
    try:
        kept = distill.seed(lex, fake_teacher(seed_reply, None), tmp_path, 1,
                            distill.TestGuard())
    finally:
        distill.random.Random.sample = orig
    assert kept == 2
    sources = distill._read(tmp_path / "sources.jsonl")
    assert [s["target"] for s in sources] == ["fall-back-to", None]

    rewrites = {
        sources[0]["id"]: "If the cache is down, we {{fall-back-to|fall back to}} the database.",
        sources[1]["id"]: "Run `make tests` before pushing. Thanks.",  # code changed
    }
    teacher = fake_teacher(None, lambda i: rewrites[i])
    assert distill.rewrite(lex, index, teacher, tmp_path) == 2
    assert distill.rewrite(lex, index, teacher, tmp_path) == 0  # resumable: nothing left

    counts = distill.export(lex, tmp_path)
    assert counts["train"] + counts["valid"] == 1
    assert counts["rejected"] == 1
    rejected = distill._read(tmp_path / "rejected.jsonl")
    assert rejected[0]["why"] == "protected text changed"
    example = (distill._read(tmp_path / "train.jsonl") or
               distill._read(tmp_path / "valid.jsonl"))[0]
    roles = [m["role"] for m in example["messages"]]
    assert roles == ["system", "user", "assistant"]
    assert "fall-back-to | Fall back to" in example["messages"][1]["content"]
    assert example["messages"][1]["content"].endswith(sources[0]["text"])


@pytest.mark.parametrize(("reply", "why"), [
    ("", "empty"),
    ("If the cache is down, we {{degrade-gracefully|use}} the database instead.",
     "bad marker degrade-gracefully|use"),
    ("If the cache is down, we use the database instead.", "no phrase used"),
    ("The cache is down. We {{fall-back-to|fall back to}} the database.",
     "unmarked sentence changed"),
])
def test_check_rejects(lex, reply, why):
    source = {"text": "If the cache is down, we use the database instead.",
              "target": "fall-back-to"}
    row = {"rewrite": reply, "candidates": ["fall-back-to", "degrade-gracefully"]}
    assert distill.check(lex, source, row) == (False, why)


def test_check_repairs_a_wrong_id_when_the_words_are_an_offered_phrase(lex):
    source = {"text": "If the cache is down, we use the database instead.",
              "target": "fall-back-to"}
    row = {"rewrite": "If the cache is down, we {{degrade-gracefully|fall back to}} the database.",
           "candidates": ["fall-back-to", "degrade-gracefully"]}
    assert distill.check(lex, source, row) == (True, "")
    assert "{{fall-back-to|fall back to}}" in distill._clean_reply(lex, row)


def test_check_keeps_an_opener_added_before_a_colon(lex):
    # the scorer splits at colons; the distill check must not, or "Plan B: if the
    # cache…" leaves a lowercase "if the cache…" that looks like a changed sentence
    source = {"text": "If the cache is down, we use the database instead.",
              "target": "fall-back-to"}
    row = {"rewrite": "We {{fall-back-to|fall back to}} a plan: if the cache is down, "
                      "we use the database instead.",
           "candidates": ["fall-back-to"]}
    assert distill.check(lex, source, row) == (True, "")


def test_angle_prompt_asks_for_three_levels_and_an_exchange(lex):
    targets = [lex.by_id["fall-back-to"]]
    prompt = distill.angle_seed_prompt(targets, 1, distill.random.Random(0))
    assert "Write 4 short texts" in prompt
    for level in distill.LEVELS:
        assert f'"{level}"' in prompt
    assert '"user"' in prompt and "situation" in prompt
    assert "TARGET fall-back-to" in prompt


def test_definition_overlap_flags_dictionary_copies():
    definition = "The state of being completely filled or soaked with something"
    copy = "The towel is completely soaked and filled with water."
    natural = "That sponge is holding all the water it can."
    assert distill.definition_overlap(copy, definition) > distill.DEFINITION_OVERLAP_MAX
    assert distill.definition_overlap(natural, definition) == 0.0


def test_angle_seeds_keep_level_and_user_and_drop_copies(lex, tmp_path):
    entry = lex.by_id["fall-back-to"]
    copy = " ".join(sorted(distill.content_words(entry.definition)))  # all key words
    seed_reply = [
        {"target": "fall-back-to", "level": "plain",
         "text": "If the cache is down, we use the database instead."},
        {"target": "fall-back-to", "level": "implied", "user": "What if the cache dies?",
         "text": "The database is still there, so users won't notice."},
        {"target": "fall-back-to", "level": "indirect", "text": copy},  # dictionary copy
        {"target": None, "text": "Run the tests before you push."},
    ]
    pool = [entry] * 50
    orig = distill.random.Random.sample
    distill.random.Random.sample = lambda self, seq, n: (pool[:n] if seq and hasattr(
        seq[0], "phrase") else orig(self, seq, n))
    try:
        kept = distill.seed(lex, fake_teacher(seed_reply, None), tmp_path, 1,
                            distill.TestGuard(), angles=True)
    finally:
        distill.random.Random.sample = orig
    rows = distill._read(tmp_path / "sources.jsonl")
    assert kept == 3
    assert [r.get("level") for r in rows] == ["plain", "implied", None]
    assert rows[1]["user"] == "What if the cache dies?"


def test_rewrite_prompt_shows_the_user_message_as_context_only(lex):
    source = {"id": "s1", "user": "What if the cache dies?",
              "text": "The database is still there."}
    prompt = distill.rewrite_prompt(lex, [(source, [lex.by_id["fall-back-to"]])])
    assert "CONTEXT (the user's message" in prompt
    assert prompt.index("What if the cache dies?") < prompt.index("ANSWER:\nThe database")


def test_teacher_failures_stop_with_retry_later(lex, tmp_path):
    def broken(prompt, system):
        raise RuntimeError("usage limit")
    with pytest.raises(SystemExit) as stop:
        distill.seed(lex, broken, tmp_path, 1, distill.TestGuard())
    assert stop.value.code == distill.EXIT_RETRY_LATER


def test_guard_drops_test_case_copies():
    guard = distill.TestGuard()
    test_text = next(c["text"] for c in distill.load_cases() if c["split"] == "test")
    assert guard.too_close(test_text)
    assert not guard.too_close("A completely unrelated sentence about penguins and tea.")


def test_embedder_brings_paraphrase_targets_into_the_list(lex):
    """Word overlap misses "uses the database instead" -> "fall back to"; meaning doesn't."""
    def fake_embed(texts):
        return [[1.0, 0.0] if ("instead" in t or t.startswith("Fall back to")) else [0.0, 1.0]
                for t in texts]
    text = "When the cache is unavailable, the service uses the database instead."
    plain = CandidateIndex(lex.entries, lex.matcher)
    assert "fall-back-to" not in [e.id for e in plain.select(text, 20)]
    embedded = CandidateIndex(lex.entries, lex.matcher, fake_embed)
    assert "fall-back-to" in [e.id for e in embedded.select(text, 20)]


def test_grok_teacher_polls_and_strips_control_characters():
    from lesmots.lexrender.distill import grok_complete

    calls = []
    replies = iter([{"run_id": "run_1", "status": "queued"},
                    {"status": "running"},
                    {"status": "completed", "final_output": "ok\x07 text\x00"}])

    def http(method, url, body):
        calls.append((method, url, body))
        return next(replies)

    complete = grok_complete("http://gw/grokbot/", poll=0, http=http,
                             sleep=lambda s: None, clock=lambda: 0.0)
    assert complete("TASK", "SYS") == "ok text"
    assert calls[0] == ("POST", "http://gw/grokbot/v1/runs", {"prompt": "SYS\n\nTASK"})
    assert calls[1][1] == "http://gw/grokbot/v1/runs/run_1"


def test_grok_teacher_raises_on_timeout_status():
    import pytest

    from lesmots.lexrender.distill import grok_complete

    replies = iter([{"run_id": "r", "status": "running"}, {"status": "timed_out"},
                    {"run_id": "r2", "status": "running"}, {"status": "failed"}])
    complete = grok_complete("http://gw", poll=0, http=lambda *a: next(replies),
                             sleep=lambda s: None, clock=lambda: 0.0)
    with pytest.raises(RuntimeError):
        complete("t", "s")


def test_grok_teacher_retries_once():
    from lesmots.lexrender.distill import grok_complete

    replies = iter([{"run_id": "r", "status": "failed"},
                    {"run_id": "r2", "status": "completed", "final_output": "fine"}])
    complete = grok_complete("http://gw", poll=0, http=lambda *a: next(replies),
                             sleep=lambda s: None, clock=lambda: 0.0)
    assert complete("t", "s") == "fine"


def test_batches_stay_under_the_byte_limit():
    from lesmots.lexrender import distill
    from lesmots.lexrender.evaluate import Lexicon

    lex = Lexicon.load()
    cands = lex.entries[:40]
    items = [({"id": f"a{i}", "text": "The service uses the database instead. " * 5}, cands)
             for i in range(10)]
    whole = len(distill.rewrite_prompt(lex, items).encode())
    batches = distill._batches(lex, items, 10, whole // 3)
    assert len(batches) > 1 and sum(len(b) for b in batches) == 10
    assert all(len(distill.rewrite_prompt(lex, b).encode()) <= whole // 3 for b in batches)
    assert distill._batches(lex, items, 10, 0) == [items]


def test_rewrite_runs_batches_in_parallel_and_resumes(lex, index, tmp_path):
    import threading
    import time

    sources = [{"id": f"s{i:03d}", "batch": 0, "target": None,
                "text": f"Answer number {i} uses the database instead."} for i in range(25)]
    (tmp_path / "sources.jsonl").write_text("".join(json.dumps(s) + "\n" for s in sources))
    active = peak = 0
    lock = threading.Lock()

    def slow(i):
        return f"Answer number {int(i[1:])} uses the database instead."

    base = fake_teacher(None, slow)

    def teacher(prompt, system):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return base(prompt, system)

    assert distill.rewrite(lex, index, teacher, tmp_path, limit=10, workers=3) == 10
    assert distill.rewrite(lex, index, teacher, tmp_path, workers=3) == 15  # skips done
    assert peak >= 2
    ids = [r["id"] for r in distill._read(tmp_path / "rewrites.jsonl")]
    assert sorted(ids) == [s["id"] for s in sources]


def test_injected_target_is_not_always_last(lex, index):
    """A target the shortlist missed goes in at a random, repeatable position."""
    positions = set()
    for i in range(12):
        source = {"id": f"s{i:04d}", "target": "fall-back-to",
                  "text": "The weather was pleasant and the tea was warm."}
        cands = [e.id for e in distill.candidates_for(index, lex, source, 20)]
        assert len(cands) == 20 and cands.count("fall-back-to") == 1
        assert cands == [e.id for e in distill.candidates_for(index, lex, source, 20)]
        positions.add(cands.index("fall-back-to"))
    assert len(positions) > 3


@pytest.mark.parametrize("group", [
    "write writes wrote written writing",
    "bake bakes baked baking",
    "stop stops stopped stopping",
    "run runs ran running",
    "fall falls fell fallen falling",
    "agree agrees agreeing",
    "study studies studied studying",
    "process processes",
    "status statuses",
    "control controlled controlling",
])
def test_stem_gives_every_form_one_key(group):
    from lesmots.lexrender.candidates import _stem
    assert len({_stem(w) for w in group.split()}) == 1


def test_stem_keeps_unrelated_words_apart():
    from lesmots.lexrender.candidates import _stem
    words = ["cat", "cut", "write", "white", "stop", "step", "fall", "fail", "process",
             "progress", "status", "state"]
    assert len({_stem(w) for w in words}) == len(words)


def test_word_overlap_matches_irregular_forms():
    from lesmots.lexrender.candidates import content_words
    assert content_words("We wrote it down") & content_words("write it down")


def test_render_prompt_puts_per_answer_parts_last(lex):
    a = distill.student_prompt(lex, "we use the database instead", lex.entries[:5])
    b = distill.student_prompt(lex, "a completely different answer", lex.entries[:5])
    assert b.startswith(a[: a.index("ANSWER:")])  # the shared part is a cacheable prefix
    entry = next(e for e in lex.entries if e.synonyms and len(e.synonyms[0].split()) == 1
                 and any(h.kind == "synonym" for h in lex.matcher.find(f"x {e.synonyms[0]} y")))
    p = distill.student_prompt(lex, f"x {entry.synonyms[0]} y", [entry, *lex.entries[:5]])
    assert p.index("synonyms of lexicon entries") > p.index("LEXICON (id | phrase):")


def test_eager_nudge_reaches_only_the_teacher(lex, index):
    source = {"id": "s1", "text": "We use the database instead.", "target": None}
    cands = index.select(source["text"], 10)
    assert distill.EAGER_NUDGE in distill.rewrite_prompt(lex, [(source, cands)], eager=True)
    assert distill.EAGER_NUDGE not in distill.rewrite_prompt(lex, [(source, cands)])
    assert distill.EAGER_NUDGE not in distill.student_prompt(lex, source["text"], cands)


def test_a_common_word_target_never_enters_the_shortlist():
    from lesmots.lexrender.candidates import CandidateIndex, is_common
    from lesmots.lexrender.evaluate import Lexicon

    lex = Lexicon.load()
    common = next(e for e in lex.entries if is_common(e.phrase))
    index = CandidateIndex(lex.entries, lex.matcher, None)
    source = {"id": "x", "target": common.id, "text": "That idea was not very bright."}
    chosen = distill.candidates_for(index, lex, source, 40)
    assert common.id not in [e.id for e in chosen]


# --- upgrades (2026-12): each one is off by default, so a run can turn on one at a time ---

def test_trap_seeds_need_the_synonym_and_are_offered_but_must_stay_unused(lex, tmp_path):
    retention = lex.by_id["retention"]
    orig = distill.trap_pool
    distill.trap_pool = lambda pool: [retention]
    reply = [
        {"trap": "retention", "text": "The sponge is holding a lot of water."},  # kept
        {"trap": "retention", "text": "The sponge is soaked."},  # no synonym: no hint
        {"trap": "fall-back-to", "text": "We are holding the line."},  # not a trap given
    ]
    try:
        distill.seed(lex, fake_teacher(reply, None), tmp_path, 1, distill.TestGuard(),
                     traps=1)
    finally:
        distill.trap_pool = orig
    rows = [r for r in distill._read(tmp_path / "sources.jsonl") if r.get("trap")]
    assert [(r["trap"], r["target"]) for r in rows] == [("retention", None)]
    index = CandidateIndex(lex.entries, lex.matcher)
    cands = distill.candidates_for(index, lex, rows[0], 10)
    assert "retention" in [e.id for e in cands]
    # the student sees the hint...
    assert '"holding" -> retention' in distill.student_prompt(lex, rows[0]["text"], cands)
    # ...and the right rewrite leaves it alone
    bad = {"rewrite": "The sponge is {{retention|retention}} a lot of water.",
           "candidates": ["retention"]}
    assert distill.check(lex, rows[0], bad) == (False, "fell for the trap retention")
    good = {"rewrite": rows[0]["text"], "candidates": ["retention"]}
    assert distill.check(lex, rows[0], good) == (True, "")


def test_trap_prompt_lists_the_word_and_keeps_the_targets(lex):
    targets = [lex.by_id["fall-back-to"]]
    plain = distill.seed_prompt(targets, 1, distill.random.Random(0))
    with_trap = distill.seed_prompt(targets, 1, distill.random.Random(0),
                                    [(lex.by_id["retention"], "holding")])
    assert "TRAP retention" not in plain and 'TRAP retention: the word "holding"' in with_trap
    assert with_trap.startswith("Write 3 short texts")


def test_pick_targets_fills_the_floor_first_and_skips_capped_entries(lex):
    pool = lex.entries[:30]
    counts = distill.Counter({e.id: 5 for e in pool})
    counts[pool[3].id] = 0
    counts[pool[7].id] = 1
    for e in pool[10:]:
        counts[e.id] = 8  # at the cap
    picked = distill.pick_targets(pool, 4, distill.random.Random(1), counts, floor=2, cap=8)
    ids = [e.id for e in picked]
    assert ids[:2] == [pool[3].id, pool[7].id]
    assert all(counts[i] < 8 for i in ids) and len(set(ids)) == 4


def test_export_cap_drops_examples_past_it(lex, tmp_path):
    text = "If the cache is down, we use the database instead. Item {}."
    sources = [{"id": f"s{i}", "batch": 0, "target": "fall-back-to",
                "text": text.format(i)} for i in range(5)]
    rewrites = [{"id": s["id"], "candidates": ["fall-back-to"],
                 "rewrite": s["text"].replace("use the database instead",
                                              "{{fall-back-to|fall back to}} the database")}
                for s in sources]
    distill._append(tmp_path / "sources.jsonl", sources)
    distill._append(tmp_path / "rewrites.jsonl", rewrites)
    counts = distill.export(lex, tmp_path, cap=2)
    assert counts["train"] + counts["valid"] == 2 and counts["rejected"] == 3
    assert counts["most_linked"] == [("fall-back-to", 2)]
    assert distill.example_links(tmp_path / "train.jsonl")["fall-back-to"] <= 2
    assert distill.export(lex, tmp_path)["rejected"] == 0  # no cap: all kept


def test_implied_seeds_link_their_target_or_nothing(lex):
    source = {"text": "If the cache is down, we use the database instead.",
              "target": "fall-back-to", "level": "implied"}
    other = {"rewrite": "If the cache is down, we {{degrade-gracefully|degrade gracefully}}.",
             "candidates": ["fall-back-to", "degrade-gracefully"]}
    nothing = {"rewrite": source["text"], "candidates": ["fall-back-to"]}
    assert distill.check(lex, source, nothing) == (False, "no phrase used")  # old rule
    assert distill.check(lex, source, nothing, implied_strict=True) == (True, "")
    assert distill.check(lex, source, other, implied_strict=True) == (
        False, "implied seed linked another entry")
    plain = {**source, "level": "plain"}
    assert distill.check(lex, plain, nothing, implied_strict=True) == (False, "no phrase used")


def test_no_added_words_rejects_new_content_outside_markers(lex):
    source = {"text": "If the cache is down, we use the database instead.",
              "target": "fall-back-to"}
    padded = {"rewrite": "If the cache is down, we {{fall-back-to|fall back to}} the "
                         "replica database.", "candidates": ["fall-back-to"]}
    clean = {"rewrite": "If the cache is down, we {{fall-back-to|fall back to}} the database.",
             "candidates": ["fall-back-to"]}
    assert distill.check(lex, source, padded) == (True, "")  # old rule lets it through
    assert distill.check(lex, source, padded, no_added_words=True) == (
        False, "added words: replica")
    assert distill.check(lex, source, clean, no_added_words=True) == (True, "")


TWO = ("If the cache is down, we use the database instead. "
       "Then we slowly turn features off.")
LINKED_A = ("If the cache is down, we {{fall-back-to|fall back to}} the database. "
            "Then we {{degrade-gracefully|degrade gracefully}}.")
LINKED_B = ("If the cache is down, we {{fall-back-to|fall back to}} the database. "
            "Then we slowly turn features off.")


def _row(rewrite):
    return {"id": "s1", "rewrite": rewrite, "candidates": ["fall-back-to",
                                                           "degrade-gracefully"]}


def test_agree_keeps_only_links_both_teachers_made(lex):
    source = {"id": "s1", "text": TWO, "target": "fall-back-to"}
    # A linked one more than B: B's rewrite is exactly the agreed set
    row, why = distill.agree(lex, source, _row(LINKED_A), _row(LINKED_B))
    assert (row["rewrite"], why) == (LINKED_B, "")
    # B failed its own checks but agreed on fall-back-to: A's other sentence is put back
    broken_b = _row("The cache is down. We {{fall-back-to|fall back to}} the database. "
                    "Then we slowly turn features off.")
    row, _ = distill.agree(lex, source, _row(LINKED_A), broken_b)
    assert distill._clean_reply(lex, row) == LINKED_B
    # no overlap on a target seed: nothing agreed, so no phrase, so rejected
    only_b = _row("If the cache is down, we use the database instead. "
                  "Then we {{degrade-gracefully|degrade gracefully}}.")
    row, why = distill.agree(lex, source, _row(LINKED_B), only_b)
    assert row is None and why.startswith("teachers disagree")
    assert distill.agree(lex, source, _row(LINKED_A), None) == (None, "no second opinion")


def test_strip_links_needs_matching_sentences():
    assert distill.strip_links(LINKED_A, TWO, {"fall-back-to"}) == LINKED_B
    assert distill.strip_links(LINKED_A, TWO, set()) == TWO
    assert distill.strip_links("One. " + LINKED_A, TWO, set()) is None


def test_export_agree_and_second_teacher_reads_the_first_ones_sources(lex, index, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    distill._append(a / "sources.jsonl", [{"id": "s1", "batch": 0, "target": "fall-back-to",
                                           "text": TWO}])
    distill.rewrite(lex, index, fake_teacher(None, lambda i: LINKED_A), a)
    distill.rewrite(lex, index, fake_teacher(None, lambda i: LINKED_B), b, sources_from=a)
    assert distill._read(b / "sources.jsonl") == distill._read(a / "sources.jsonl")
    counts = distill.export(lex, a, agree_with=b)
    assert counts["train"] + counts["valid"] == 1
    example = (distill._read(a / "train.jsonl") or distill._read(a / "valid.jsonl"))[0]
    assert example["messages"][2]["content"] == LINKED_B


def test_glosses_add_a_meaning_column_only_when_given(lex):
    cands = [lex.by_id["fall-back-to"], lex.by_id["degrade-gracefully"]]
    plain = distill.student_prompt(lex, "we use the database instead", cands)
    glossed = distill.student_prompt(lex, "we use the database instead", cands,
                                     {"fall-back-to": "switch to a backup option"})
    assert "LEXICON (id | phrase):" in plain and "| meaning" not in plain
    assert "LEXICON (id | phrase | meaning):" in glossed
    assert "fall-back-to | Fall back to ... | switch to a backup option" in glossed
    assert "degrade-gracefully | degrade gracefully\n" in glossed  # no gloss: two columns


def test_write_glosses_is_resumable_and_drops_long_ones(lex, tmp_path):
    calls = []

    def teacher(prompt, system):
        assert system == distill.GLOSS_SYSTEM
        ids = [line[2:].split(":")[0] for line in prompt.splitlines() if line.startswith("- ")]
        calls.append(len(ids))
        return json.dumps({i: ("one two three four five six seven eight nine ten eleven"
                               if i == ids[0] else f"meaning of {i}.") for i in ids})

    path = tmp_path / "glosses.json"
    missing = distill.write_glosses(lex, teacher, path)
    glosses = json.loads(path.read_text())
    assert missing == len(calls)  # the first of each batch was too long
    assert glosses["fall-back-to"] == "meaning of fall-back-to"
    calls.clear()
    assert distill.write_glosses(lex, lambda p, s: json.dumps(
        {line[2:].split(":")[0]: "short" for line in p.splitlines() if line.startswith("- ")}),
        path) == 0


def _sense_embed(texts):
    """A fake embedder with two senses: keeping customers, and everything else."""
    return [[1.0, 0.0] if ("customer" in t or t.startswith("retention:")) else [0.0, 1.0]
            for t in texts]


def test_hints_in_another_sense_are_dropped_only_when_asked(lex):
    index = CandidateIndex(lex.entries, lex.matcher, _sense_embed)
    cands = [lex.by_id["retention"]]
    sponge = "The sponge is holding a lot of water."
    churn = "We are holding most customers this quarter."
    hits = [h for h in lex.matcher.find(sponge + " " + churn) if h.entry_id == "retention"]
    assert index.hint_similarity(sponge + " " + churn, hits) == [0.0, 1.0]
    assert '"holding" -> retention' in distill.student_prompt(lex, sponge, cands)
    gated = distill.student_prompt(lex, sponge, cands, index=index, hint_min=0.5)
    assert "-> retention" not in gated
    assert '"holding" -> retention' in distill.student_prompt(lex, churn, cands, index=index,
                                                              hint_min=0.5)
    with pytest.raises(ValueError):
        distill.student_prompt(lex, sponge, cands, hint_min=0.5)


def test_hint_calibration_labels_right_and_wrong_hints(lex):
    from lesmots.lexrender.evaluate import hint_calibration

    index = CandidateIndex(lex.entries, lex.matcher, _sense_embed)
    cases = [{"id": "a", "text": "We are holding most customers.", "expect_any": ["retention"]},
             {"id": "b", "text": "The sponge is holding water.", "expect_none": True}]
    report = hint_calibration(lex, index, cases, thresholds=(0.5,))
    assert (report["right"], report["wrong"]) == (1, 1)
    assert report["thresholds"]["0.50"] == {"right_kept": 1, "wrong_kept": 0}


def test_entries_shadowed_by_another_heading_are_never_seed_targets(lex):
    # "hit a snag" resolves to the comparison entry "blocked on [X] vs. ... hit a snag"
    assert lex.matcher.resolve("hit a snag") != "hit-a-snag"
    ids = {e.id for e in distill.linkable(lex)}
    assert "hit-a-snag" not in ids and "fall-back-to" in ids
