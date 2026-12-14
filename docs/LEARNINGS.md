# Learnings log: lesMots / Mots

A running log of what this project has learned while building **Mots**, an open-source lexicon-render model. The overview below describes the project; the dated log under it collects lessons. Add new lessons as a new dated entry at the top of the log.

## Overview

**What it is:** a language-learning tool that rewrites text so it uses phrases from a curated English lexicon of about 970 entries. Each phrase links to its definition, so learners see the vocabulary in real context. The lexicon is open source on GitHub ([marinelj/lesMots](https://github.com/marinelj/lesMots)).

**My role:** project lead and product owner. I set the direction, product policy (link aggressively, but never everyday words like *have* or *let*), model naming, and go/no-go calls. I orchestrated a team of AI agents (Claude, Codex, Antigravity, Grok) to do the build work.

**What was built:**

- **Distillation pipeline.** Frontier models acted as teachers, generating and cross-checking about 1,800 examples. Students were fine-tuned with LoRA on a local Mac Studio (MLX).
- **Evaluation system.** A frozen 373-case benchmark with a public half and a hidden half, an answer key, and an LLM judge that flags forced phrases and dropped facts. Results are checked with paired significance tests (McNemar).
- **Model releases:** Mots-14B v1 scored .525, Mots v2 (Qwen 3.8 27B) .650 (p<.001), and Mots v3 .664, the current best.

**Skills shown:** LLM fine-tuning and distillation, evaluation design, data curation, multi-agent orchestration, experiment planning on limited hardware, and open-source project management.

## Log

<!--
To add an entry, copy this block above the newest entry:

### YYYY-MM-DD: short title

**Lesson:** one or two sentences.
**Evidence:** the result or measurement behind it.
**Next:** what changes because of it (optional).
-->

### 2026-12-14: Key techniques and lessons, Nov–Dec 2026

The first entry sums up the project from November to December 2026.

1. **Fixing forced phrases.** Early models chased a high phrase count and jammed in phrases that changed the meaning. I added a naturalness/meaning guardrail to the judge (checks first, then most phrases, then fewest forced). I also added hard-negative "trap" examples where the right answer uses no phrase. Forced phrases fell from 130 to 66 to 47 across releases.
2. **Short glosses instead of full definitions.** Feeding the model full dictionary definitions made the prompts long and noisy. Replacing them with short, relevant meanings for each entry helped the model choose the right phrase, and it was part of the jump to Mots v2.
3. **Choosing LoRA layers × rank.** The first adapter (16 layers, low rank) plateaued at about 67% on the v1 test. Scaling to 48 layers at rank 16 (about 69M trainable parameters, 12x more) raised it to 93% with no other change, at a cost of about 6 h per run. The ceiling is memory: on a 36 GB machine, Qwen4 only fit with its last 16 layers trainable, and it underperformed. The rule I took away is to widen the adapter until validation stops improving or memory runs out, and to compare each step on a frozen test.
4. **Other lessons:**
   - **Cheap screens before expensive runs.** Each data upgrade is tested on a 14B bench (about 7 h), and only the winners are trained on the 27B model (about 30 h).
   - **Know your noise floor.** Run-to-run variation was about ±0.05, so small "wins" needed significance tests before I believed them.
   - **Protect the test set.** A hidden half, no training on test sources, and no building tests from text that later entered the lexicon (leakage).
   - **Negative results count.** A 32B base, Qwen4 at 3-bit, and extra coverage data were all tried, measured, and dropped.
   - **Cheap inference tricks.** Marker repair plus best-of-4 sampling with a checker added about 12 points without retraining.
   - **Licensing hygiene.** Only teachers whose terms permit it were used to generate training data. Claude served only as an evaluation reference.
   - **The current fix targets a trade-off.** Fewer forced phrases came with more dropped facts (the model swallows a nearby detail), so new examples teach it to keep the detail next to the phrase.
