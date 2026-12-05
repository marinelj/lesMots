"""Graded scoring for test v3: right (1), safe miss (0.5), wrong (0)."""

import pytest

from lesmots.lexrender import evaluate, grade


@pytest.fixture(scope="module")
def lex():
    return evaluate.Lexicon.load()


TARGET = {"id": "t", "kind": "paraphrase", "split": "test",
          "text": "If the cache is unavailable, the service uses the database instead.",
          "expect_any": ["fall-back-to"], "forbid": ["devops"]}
NONE = {"id": "n", "kind": "none", "split": "test", "expect_none": True,
        "text": "The invoice total is $9.99.", "forbid": ["lucrative"]}


def test_target_linked_is_right(lex):
    r = grade.grade(lex, TARGET, "If the cache is unavailable, the service "
                    "{{fall-back-to|falls back to}} the database.")
    assert (r["grade"], r["verdict"]) == (1.0, "right")


def test_unchanged_answer_is_a_safe_miss(lex):
    r = grade.grade(lex, TARGET, TARGET["text"])
    assert (r["grade"], r["verdict"]) == (0.5, "miss")


def test_phrase_forced_into_a_none_case_is_wrong(lex):
    r = grade.grade(lex, NONE, "The invoice total is {{lucrative|lucrative}} at $9.99.")
    assert r["grade"] == 0.0 and r["verdict"] in ("forced", "broken")
    assert grade.grade(lex, NONE, NONE["text"])["grade"] == 1.0


def test_forbidden_near_miss_is_wrong_even_beside_the_target(lex):
    case = {**TARGET, "forbid": ["intact"]}
    r = grade.grade(lex, case, "If the cache is unavailable, the service "
                    "{{fall-back-to|falls back to}} the database, which stays {{intact|intact}}.")
    assert r["grade"] == 0.0


def test_added_words_are_unverified_until_a_ruling(lex):
    reply = ("If the cache is unavailable, the service {{fall-back-to|falls back to}} "
             "the backup database.")
    r = grade.grade(lex, TARGET, reply)
    assert (r["grade"], r["verdict"], r["added"]) == (0.5, "unverified", ["backup"])
    assert grade.grade(lex, TARGET, reply, meaning_ok=True)["grade"] == 1.0
    assert grade.grade(lex, TARGET, reply, meaning_ok=False)["grade"] == 0.0


def test_light_words_and_possessives_are_not_added_meaning():
    assert grade.added_words("The run isn't moving and it must not change.",
                             "The run is {{stalled|stalled}} and it must remain intact.") == [
        "intact"]
    assert grade.added_words("The painting's frame.", "The painting’s frame.") == []
    assert grade.added_words("We practice regularly.", "Regular practice, we do.") == []


def test_expect_all_gives_partial_credit(lex):
    case = {"id": "m", "kind": "multi", "split": "test", "expect_all": ["fall-back-to", "intact"],
            "text": "If the cache is unavailable, the service uses the database instead."}
    r = grade.grade(lex, case, "If the cache is unavailable, the service "
                    "{{fall-back-to|falls back to}} the database.")
    assert r["grade"] == 0.75


def test_compare_and_disagree():
    a = [{"id": str(i), "grade": g} for i, g in enumerate([1, 1, 1, 0.5, 1, 1])]
    b = [{"id": str(i), "grade": g} for i, g in enumerate([1, 0, 0.5, 0.5, 0.5, 1])]
    out = grade.compare(a, b, boots=200)
    assert (out["a_better"], out["b_better"], out["full_credit_only_a"]) == (3, 0, 3)
    assert out["mean_diff"] == pytest.approx(0.3333, abs=1e-4)
    rows = grade.disagree({"a": a, "b": b})
    assert [r["id"] for r in rows] == ["1", "2", "3", "4"]
    assert [r["spread"] for r in rows] == [1, 0.5, 0, 0.5]


def test_v3_files_are_held_out():
    assert evaluate.TEST_V3 in evaluate.HELD_OUT


def test_expect_all_alternatives(lex):
    case = {"id": "m", "kind": "multi", "split": "test",
            "expect_all": ["fall-back-to|intact", "devops"],
            "text": "If the cache is unavailable, the service uses the database instead."}
    r = grade.grade(lex, case, "If the cache is unavailable, the service "
                    "{{fall-back-to|falls back to}} the database.")
    assert r["grade"] == 0.75


def test_judge_rulings(lex):
    reply = ("If the cache is unavailable, the service {{fall-back-to|falls back to}} "
             "the backup database.")
    assert grade.grade(lex, TARGET, reply, forced=[])["grade"] == 1.0
    # the key outranks the judge on entries it names
    assert grade.grade(lex, TARGET, reply, forced=["fall-back-to"])["grade"] == 1.0
    extra = reply.replace("database.", "database, which stays {{intact|intact}}.")
    assert grade.grade(lex, TARGET, extra, forced=["intact"])["grade"] == 0.0
    assert grade.grade(lex, {**TARGET, "accept": ["intact"]}, extra,
                       forced=["intact"])["grade"] == 1.0
    r = grade.grade(lex, TARGET, reply)
    assert grade.to_judge(TARGET, r)  # added words: needs a ruling
    plain = grade.grade(lex, TARGET, "If the cache is unavailable, the service "
                        "{{fall-back-to|falls back to}} the database.")
    assert not grade.to_judge(TARGET, plain)  # only the expected link: nothing to ask


def test_judge_replies_reads_verdicts_and_skips_malformed(lex):
    import json as _json
    items = [("0", "a", "x {{fall-back-to|falls back to}} y"),
             ("1", "b", "x {{fall-back-to|falls back to}} y {{intact|intact}}")]

    def critic(prompt, system):
        return _json.dumps({"0": {"verdicts": ["forced"]}, "1": {"verdicts": ["ok"]}})

    out = grade.judge_replies(lex, items, critic, batch=8, workers=1)
    assert out == {"0": ["fall-back-to"]}  # item 1 has 2 markers but 1 verdict: no ruling


def test_dropped_facts(lex):
    case = {"id": "d", "kind": "paraphrase", "split": "test", "expect_any": ["fall-back-to"],
            "text": "If the cache is unavailable for two hours, the service uses the database."}
    kept = ("If the cache is unavailable for two hours, the service "
            "{{fall-back-to|falls back to}} the database.")
    lost = "If the cache is unavailable, the service {{fall-back-to|falls back to}} the database."
    # "uses" goes too: the phrase stands in for it, so only the judge can tell
    assert grade.dropped_words(case["text"], lost) == ["hour", "two", "use"]
    r = grade.grade(lex, case, lost)
    assert r["grade"] == 1.0 and grade.to_check_facts(case, r)  # no ruling: grade unchanged
    assert grade.grade(lex, case, lost, dropped=["for two hours"])["verdict"] == "dropped"
    assert grade.grade(lex, case, lost, dropped=["for two hours"])["grade"] == 0.0
    assert grade.grade(lex, case, kept, dropped=[])["grade"] == 1.0
    assert grade.grade(lex, case, case["text"])["dropped"] == []


def test_judge_facts_reads_lists_and_skips_malformed():
    import json as _json
    items = [("0", "a two-hour window", "a window"), ("1", "b", "b"), ("2", "c", "c")]

    def critic(prompt, system):
        assert "=== ITEM 2 ===" in prompt and system == grade.FACTS_SYSTEM
        return _json.dumps({"0": {"dropped": ["two-hour"]}, "1": {"dropped": []},
                            "2": {"dropped": "none"}})

    assert grade.judge_facts(items, critic, batch=8, workers=1) == {
        "0": ["two-hour"], "1": []}


def test_v3_public_half_is_well_formed(lex):
    cases = evaluate.load_cases(evaluate.TEST_V3)
    assert len(cases) == 189 and len({c["id"] for c in cases}) == 189
    for c in cases:
        assert c["split"] == "test" and c["kind"] and c["text"].strip()
        named = [x for k in ("expect_any", "expect_all", "accept", "forbid")
                 for t in c.get(k, []) for x in t.split("|")]
        assert all(x in lex.by_id for x in named), c["id"]
