# Render model test set

A fixed test set for the model behind remote render, so Codex, a stock local model
(Ollama) and a fine-tuned adapter can be compared on the same cases.

- `handwritten.jsonl`: 75 hand-written cases. The match policy is aggressive: exposure
  counts, so the summary also reports `phrases_per_case`.
  - `paraphrase`: a phrase fits, but the answer says it in plain words.
  - `open`: plain answers; any correct use of phrases passes (aggressive policy).
  - `none`: five texts no phrase can touch without changing the facts ("Yes.").
  - `protected`: code, URLs and Markdown that must come back unchanged.
- `test-frozen.jsonl`: the 95 held-out `test` cases, frozen on 2026-11-17 as they were
  when every step 2 baseline was scored. `build` copies them as they are and never
  rebuilds them, so scores stay comparable across lexicon versions (rebuilding from v17
  used to swap 4 synonym cases between the splits). Never use them, or their sentences,
  as training data. Don't add, remove or reword cases: a new test set is a new file.
  The only allowed edit is an answer-key fix that accepts another valid answer, logged
  here with the date:
  - 2026-11-17: four synonym cases swapped in a word that is itself a lexicon entry, so
    linking that entry is also right: `syn-divisor` (+`denominator`), `syn-inherit`
    (+`derive`), `syn-underwrite` (+`guarantee-noun`), `syn-lucrative` (+`profitable`).
    `build` no longer makes such cases. Two judgment calls: `syn-capable`
    (+`capable-of-gerund`, the entry for "capable of doing") and `syn-meantime`
    (+`meanwhile`). The matcher also started accepting
    "baked into" for "be baked into", "feel the shake" for "feel-the-shake" and
    separable phrasal verbs ("hand the work off to"), which fixes `para-24`, `para-12`
    and `syn-feel-the-shake` without editing them.
  - 2026-11-17: single everyday words are never linked (`forms.COMMON_WORDS`, Marine's
    rule). Six synonym cases targeted such an entry, so they now expect no link:
    `syn-latest`, `syn-reject`, `syn-spring`, `syn-square`, `syn-stick`, `syn-swap`.
- `test-v2.jsonl`: test v2, 94 cases, made on 2026-11-25 because 11 machine-made synonym
  inputs were garbled (the swap took a synonym from the wrong sense, e.g. "threw the L1
  penalty" for lasso). `test-frozen.jsonl` stays as v1, so earlier scores stay on record;
  score new runs on both and report them apart. Marine reviewed and approved each change:
  - dropped `syn-havel` ("Václav proper noun was…": a name has no synonym);
  - rewrote the input only, answer key unchanged: `syn-lasso` (the rope loop),
    `syn-spring` (the warm season after winter), `syn-stick` (a pointer), `syn-tangle`
    (an entanglement), `syn-euclidean` (flat-plane geometry), `syn-streaky` (bacon striped
    with fat), `syn-ablation` (laser tissue removal), `syn-cartesian` (x-y coordinate
    system), `syn-oversight` (a major omission), `syn-capable` (is able to process).

  The same rules as v1 apply: never train on these sentences (distill's `TestGuard`
  reads every held-out file), and never edit a case except to fix its answer key. Score
  it with `--cases eval/render/test-v2.jsonl --split test`.
- `test-v3.jsonl` (frozen 2026-12-02 after Marine reviewed the answer key): a more discriminative test. By 2026-11-30 every
  trained model (Mots-14B v1, Qwen3.8-27B, the 32B, fix 4) passed the same 79 of the 94 v2
  cases, so v2 [can't tell](https://github.com/marinelj/lesMots/blob/main/lexicon/lexicon.md#313-you-cant-tell-a-from-b)
  a better model from a tie. v3 is built from a candidate pool of
  [edge cases](https://github.com/marinelj/lesMots/blob/main/lexicon/lexicon.md#4428-edge-cases)
  (no phrase belongs, near-miss wording, implied meanings, several phrases, code), keeps
  the cases the models don't all get right, and is graded with `grade.py` (below). Half of
  it is public here; the other half stays
  [held-out](https://github.com/marinelj/lesMots/blob/main/lexicon/lexicon.md#4418-held-out)
  in the private data repo, and distill reads it through `LEXRENDER_HELD_OUT`. The frozen set
  has 373 cases: 189 here and 184 held out, alternating within each kind and tier so the
  halves match in mix. It holds 259 cases the four models disagree on, 58 they all miss the
  same way (each one audited) and 56 easy anchors. Codex and Grok audited every answer key;
  10 contested cases were dropped and 32 near-miss traps moved from `forbid` to `accept`.
  Its entry ids all exist in lexicon v17, which the reference scores use. Never build
  training seeds from v3 cases or from a model's v3 failures: that is
  [leakage](https://github.com/marinelj/lesMots/blob/main/lexicon/lexicon.md#4248-leakage)
  even when no sentence is copied. Cases may carry `expect_all` (several phrases),
  `accept` (fine to link, no credit) and `forbid` (near misses that change the meaning).

  Grade replies on three levels, so a wrong link costs more than a missed one: 1 (right),
  0.5 (safe miss), 0 (wrong: a broken check, a forbidden phrase, or a phrase forced into a
  case where none belongs). A reply that adds content words outside its markers is
  `unverified` and earns at most 0.5 until a reviewer rules on it (`--meaning`).
  `grade judge` asks a critic model two things: whether a link the key doesn't name is
  forced (the key outranks the judge on entries it names), and which facts a reply drops
  or changes ("a two-hour window" becoming "a window"). A reply with a dropped fact is
  wrong (`dropped`), so always score v3 with the judge's rulings file:

      python -m lesmots.lexrender.grade score --cases eval/render/test-v3.jsonl \
          --outputs run.jsonl --out run-graded.jsonl
      python -m lesmots.lexrender.grade judge --cases eval/render/test-v3.jsonl \
          run-graded.jsonl --rulings rulings.jsonl --critic-codex-url URL
      python -m lesmots.lexrender.grade score --cases eval/render/test-v3.jsonl \
          --outputs run.jsonl --meaning rulings.jsonl --out run-graded.jsonl
      python -m lesmots.lexrender.grade compare a-graded.jsonl b-graded.jsonl
      python -m lesmots.lexrender.grade disagree a-graded.jsonl b-graded.jsonl ...

  On v2 the grades already separate more: 34 cases are not right for every model (26 where
  the models differ) against 15 under pass or fail.
- `cases.jsonl`: the frozen test cases plus every other hand-written case and up to 120
  `synonym` cases built from lexicon examples, all as `dev`. Rebuild it after editing
  the hand-written cases or the lexicon:

      python -m lesmots.lexrender.evaluate build

- `challenge.jsonl`: 20 public edge cases kept apart from the test set, because the
  reference models already pass almost every test case: prompt injection, other
  languages, Markdown tables, nested lists with code, existing links, JSON-only and
  emoji-only answers, HTML, template braces, LaTeX, shell transcripts, quotes, a long
  answer with four openings, curly quotes. Score it with `--cases eval/render/challenge.jsonl
  --split all`.

Check that the shortlist the student model sees holds the expected entry (add
`--embed-model nomic-embed-text` on the Mac Studio):

    python -m lesmots.lexrender.evaluate recall --split test

Score a model on any OpenAI-compatible endpoint, for example Ollama on the Mac Studio:

    python -m lesmots.lexrender.evaluate run --base-url http://127.0.0.1:11434/v1 \
        --model qwen2.5:7b --split test --out qwen-test.jsonl

Replies collected some other way (for example from Codex) can be scored too:

    python -m lesmots.lexrender.evaluate score --outputs replies.jsonl

The checks (all must pass) are listed at the top of `src/lesmots/lexrender/evaluate.py`.

Best-of-N (`--samples N`) keeps the reply the judge ranks first: structural checks, then
the most phrases. That rewards a phrase squeezed in to earn a link, so give it a critic
model with `--critic-codex-url` (or `--critic-base-url`): the judge then ranks by checks,
then by phrase count, and then by *fewest forced phrases* (ones a fluent writer would not
choose with no lexicon in sight), so exposure comes first and the critic breaks ties. The critic costs one call per passing sample, and
a failed call counts as no forced phrase. See `src/lesmots/lexrender/naturalness.py`.
