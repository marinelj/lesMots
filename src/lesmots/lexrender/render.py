"""Server-side rendering (remote mode, the paid tier's "MCP render").

The client sends its draft answer; the server's model rewrites it with the user's lexicon,
swaps a synonym for the entry's own phrase where that fits the context, links every
phrase it used, and logs the exposures. The text is processed in memory and never stored.

When the model can't run (no API key, a network error, a reply that doesn't look like
the answer), the result says ``fallback: "local"`` and returns the text unchanged, so the
agent renders it itself. The answer is never blocked.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable

from .forms import Match, Matcher, is_common
from .store import Entry, Store

# (prompt, system, max_tokens) -> reply text. Defaults to lesmots.llm, which reads
# ANTHROPIC_API_KEY or an OpenAI-compatible provider from the environment.
Complete = Callable[[str, str, int], str]

MARKER = re.compile(r"\{\{([a-z0-9][a-z0-9-]*)\|([^{}|\n]+)\}\}")
MAX_INPUT_CHARS = 20_000
MAX_GROWTH = 1.8  # a reply longer than this times the answer is not a light rewrite

_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://[^\s)>\]]+")
_STRUCTURE_RE = re.compile(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|>|\|)", re.MULTILINE)


def protected_spans(text: str) -> list[str]:
    """Code blocks, inline code and URLs: the parts a render must return byte for byte."""
    spans = _FENCE_RE.findall(text)
    rest = _FENCE_RE.sub(" ", text)
    spans += _INLINE_RE.findall(rest)
    spans += _URL_RE.findall(_INLINE_RE.sub(" ", rest))
    return spans


def validate(text: str, reply: str) -> str | None:
    """Why ``reply`` can't stand in for ``text``, or None when it can.

    Every check is cheap and strict, because a bad render reaches a reader: the local
    fallback (exact-match links on the original answer) is always safe.
    """
    plain = MARKER.sub(lambda m: m.group(2), reply)
    if len(plain) < 0.5 * len(text.strip()):
        return "the model's reply did not look like the answer"
    if len(plain) > MAX_GROWTH * max(len(text.strip()), 40):
        return "the model's reply is much longer than the answer"
    for span in protected_spans(text):
        if span not in reply:  # in ``reply``: a marker inside code would break it too
            return "the model changed code or a URL"
    if len(_STRUCTURE_RE.findall(plain)) != len(_STRUCTURE_RE.findall(text)):
        return "the model changed the Markdown structure"
    return None
MAX_INDEX_WORDS = 8  # the case excerpts are too long to be used as phrases

SYSTEM = (
    "You edit an assistant's answer so it uses the reader's personal lexicon. You keep the "
    "meaning, facts, structure, code, URLs and Markdown exactly as they are."
)


def _default_complete(prompt: str, system: str, max_tokens: int) -> str:
    from lesmots import llm

    return llm._call(prompt, system=system, max_tokens=max_tokens)


def _prompt(text: str, entries: list[Entry], synonym_hits: list[Match],
            glosses: dict[str, str] | None = None) -> str:
    """``glosses`` (entry id -> a short meaning, about 8 words) adds a third column to the
    lexicon, so a model with a short candidate list can tell close entries apart. The
    dedicated model's prompt uses it when it was trained with it; serving is unchanged."""
    index = "\n".join(f"{e.id} | {e.phrase}"
                      + (f" | {glosses[e.id]}" if glosses and glosses.get(e.id) else "")
                      for e in entries
                      if len(e.phrase.split()) <= MAX_INDEX_WORDS and not is_common(e.phrase))
    lines = [
        ("Rewrite the ANSWER below so it uses as many phrases from the LEXICON as fit. "
        "The reader is learning these phrases, so whenever one can replace the wording "
        "grammatically and keep the meaning, use it. Inflect them to fit the sentence "
        "(\"fall back to\" may become \"fell back to\"). Never use a phrase that changes "
        "the meaning or the facts, or that breaks the grammar."),
        ("Mark every lexicon phrase you used, including replaced synonyms, as "
        "{{entry-id|the words as they appear}}, for example {{fall-back-to|fell back to}}. "
        "The marked words must be the lexicon phrase itself, inflected to fit: to use a "
        "phrase, rewrite the sentence around it (\"we use the database instead\" becomes "
        "\"we {{fall-back-to|fall back to}} the database\"). Never put the marker around "
        "your own or the original words. "
        "Do not change anything inside code blocks or inline code. Output only the "
        "rewritten answer, with no preamble."),
        "",
        "LEXICON (id | phrase | meaning):" if glosses else "LEXICON (id | phrase):",
        index,
        "",
    ]
    # everything above is the same for every answer of one lexicon, so a prompt cache can
    # reuse it; the parts that change per answer come last
    if synonym_hits:
        lines.append(
            "These words in the answer are synonyms of lexicon entries. For each, decide "
            "from the context whether the entry's phrase is appropriate. If it is, replace "
            "the word with it; if not, leave the word as it is:")
        lines += [f'- "{h.text}" -> {h.entry_id}' for h in synonym_hits]
        lines.append("")
    lines += ["ANSWER:", text]
    return "\n".join(lines)


def render(store: Store, account_id: str, text: str, surface: str, label: str = "",
           complete: Complete | None = None) -> dict[str, object]:
    if not text.strip():
        return {"rendered": text, "used": [], "via": {}, "fallback": None}
    if len(text) > MAX_INPUT_CHARS:
        return _fallback(text, f"answer longer than {MAX_INPUT_CHARS} characters")

    entries = store.entries(account_id)
    by_id = {e.id: e for e in entries}
    matcher = store.matcher(account_id)
    hits = matcher.find(text)
    synonym_hits = [h for h in hits if h.kind == "synonym"]
    already_there = {h.entry_id for h in hits if h.kind == "phrase"}

    try:
        reply = (complete or _default_complete)(
            _prompt(text, entries, synonym_hits), SYSTEM, max(600, len(text) // 2 + 400))
    except Exception as exc:  # any model failure falls back to local rendering
        return _fallback(text, f"{type(exc).__name__}: {exc}")
    reply = (reply or "").strip()
    problem = validate(text, reply)
    if problem:
        return _fallback(text, problem)

    used: list[str] = []
    via: dict[str, str] = {}
    synonym_of = {h.entry_id: h.via for h in synonym_hits}

    def link(m: re.Match) -> str:
        entry = by_id.get(m.group(1))
        words = m.group(2)
        if entry is None or not _is_phrase(matcher, entry.id, words):
            # an unknown id, or a marker around words that aren't the entry's phrase
            # (a model that tagged the original wording instead of rewriting it)
            return words
        if entry.id not in used:
            used.append(entry.id)
        if entry.id in synonym_of and entry.id not in already_there:
            via[entry.id] = synonym_of[entry.id]
        return f"[{words}]({entry.link})" if entry.link else words

    rendered = MARKER.sub(link, reply)
    event_id = "render-" + secrets.token_hex(8)
    if used:
        store.log_exposures(account_id, event_id, used, surface=surface, label=label,
                            mode="full", via=via)
    return {"rendered": rendered, "used": used, "via": via, "event_id": event_id,
            "fallback": None}


def _is_phrase(matcher: Matcher, entry_id: str, words: str) -> bool:
    """True when ``words`` contain the entry's own phrase in some form."""
    return any(m.entry_id == entry_id and m.kind == "phrase" for m in matcher.find(words))


def _fallback(text: str, reason: str) -> dict[str, object]:
    return {"rendered": text, "used": [], "via": {}, "fallback": "local", "reason": reason}
