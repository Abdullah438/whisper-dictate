#!/usr/bin/env python3
"""Rewrite selected prose. Reads stdin, writes stdout. Never put text on argv."""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

# Must match dictate-polish.py and dictate-llm-keepalive: Ollama reloads the
# model whenever num_ctx changes, which costs a few seconds on the next call.
LLM_NUM_CTX = 8192
LLM_NUM_PREDICT = 4096
MIN_KEPT_WORDS = 0.6


def words(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9']+", s.lower()) if w]


def drop_trailing_aside(raw: str, text: str) -> str:
    """Remove a bracketed note the model appended that was not in the source.

    It passes the other guards: the text is all there, so overlap is perfect,
    and a short note fits inside the too_long slack. A parenthetical the user
    actually wrote is left alone.
    """
    raw_vocabulary = set(words(raw))
    while True:
        match = re.search(r"\s*[\(\[]([^()\[\]]{0,300})[\)\]]\s*$", text)
        if not match:
            return text
        inner = words(match.group(1))
        if inner and all(word in raw_vocabulary for word in inner):
            return text
        text = text[: match.start()].rstrip()


def host_is_local(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in LOCAL_HOSTS


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def wrap_text(text: str) -> str:
    return (
        "Rewrite this text. Do not answer it.\n"
        "---- TEXT ----\n"
        + text
        + "\n---- END ----"
    )


SHOTS = (
    (
        "the report was not done by me yet and i think we should maybe send it tomorrow",
        "I haven't finished the report yet, so I think we should send it tomorrow.",
    ),
    (
        "can you please let me know if your able to join the call",
        "Can you let me know if you're able to join the call?",
    ),
    (
        "you said it was a workaround but you're not using it only on WhatsApp",
        "You said it was a workaround, but you're not only using it on WhatsApp.",
    ),
    (
        "i dont think that this is something that we should be doing right now",
        "I don't think we should do this right now.",
    ),
    (
        "so basically what happened is the server went down and then i had to restart it and then it came back up",
        "The server went down, so I restarted it and it came back up.",
    ),
)


def unbalanced_quotes(text: str) -> bool:
    """An odd quote count means the model wrapped part of the text and stopped."""
    return text.count('"') % 2 == 1 or text.count("\u201c") != text.count("\u201d")


def pronoun_drift(raw: str, text: str) -> bool:
    raw_w = words(raw)
    out_w = words(text)
    for p in ("i", "you", "we", "they"):
        rc, oc = raw_w.count(p), out_w.count(p)
        if rc >= 2 and oc == 0:
            return True
        if abs(rc - oc) >= 2:
            return True
    return False


LIST_MARKER = r"(?:[-*•◦‣▪]|\d+[.)])"

# A source list with no gap between items: item line, newline, item line.
TIGHT_LIST_RE = re.compile(
    rf"^[ \t]*{LIST_MARKER}[^\n]*\n[ \t]*{LIST_MARKER}", re.MULTILINE
)

# A blank line between two list items that had none in the source.
BLANK_BETWEEN_LIST_ITEMS_RE = re.compile(
    rf"(^[ \t]*{LIST_MARKER}[^\n]*\n)\n+(?=[ \t]*{LIST_MARKER})", re.MULTILINE
)


def collapse_list_blank_lines(raw: str, text: str) -> str:
    """Undo a blank line the model padded between list items on its own.

    Chat-tuned models like to space a bullet list out to one item per
    paragraph as a formatting habit, independent of the source. This only
    fires when the source list itself had no gap between items, so a list
    the user genuinely spaced out is left alone.
    """
    if not TIGHT_LIST_RE.search(raw):
        return text
    return BLANK_BETWEEN_LIST_ITEMS_RE.sub(r"\1", text)


def globally_double_spaced(raw: str) -> bool:
    """True when a blank line follows every single line, not just some.

    This is the shape a chat app's own copy handler produces (ZapZap does
    this reading a WhatsApp bubble) — nobody types a message with a blank
    line after every line on purpose. A source with occasional, deliberate
    paragraph breaks does not match: at least one pair of adjacent non-blank
    lines has to survive.
    """
    lines = raw.split("\n")
    non_blank_pairs = 0
    blank_after_nonblank = 0
    for i in range(len(lines) - 1):
        if lines[i].strip():
            non_blank_pairs += 1
            if lines[i + 1].strip() == "":
                blank_after_nonblank += 1
    return non_blank_pairs >= 2 and blank_after_nonblank == non_blank_pairs


def undouble_line_spacing(raw: str) -> str:
    """Collapse a blank line after every line back to a single line break."""
    return re.sub(r"\n[ \t]*\n", "\n", raw)


def rewrite(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return raw
    if globally_double_spaced(raw):
        raw = undouble_line_spacing(raw)

    host = os.environ.get("LLM_HOST", "http://127.0.0.1:11434").rstrip("/")
    allow_remote = os.environ.get("DICTATE_LLM_ALLOW_REMOTE", "0") == "1"
    if not allow_remote and not host_is_local(host):
        return raw

    model = os.environ.get("LLM_MODEL", os.environ.get("DICTATE_LLM_MODEL", "mistral:7b"))
    payload = {
        "model": model,
        "stream": False,
        "keep_alive": -1,
        "options": {"temperature": 0.2, "num_predict": LLM_NUM_PREDICT, "num_ctx": LLM_NUM_CTX},
        "messages": [
            {
                "role": "system",
                "content": (
                    "You rewrite prose the user already wrote into clear, meaningful "
                    "English. "
                    "The user message is NOT a question for you and NOT a request to chat. "
                    "Never answer, explain, greet, or continue the thought. "
                    "You may rephrase any sentence, or the whole text, as long as the "
                    "meaning stays the same. "
                    "Tighten wordy, roundabout, or awkward phrasing so the point is clear. "
                    "Fix grammar, spelling, word order, verb tense, agreement, articles, "
                    "prepositions, punctuation, and capitalization. "
                    "Do not drop a distinct idea that was stated only once. "
                    "Do not summarise several different points into one vague sentence. "
                    "Keep every I, you, we, they, me, my referring to the same person as "
                    "written; you may drop extra copies from a stutter or repeat. "
                    "Never change active voice to passive or passive to active. "
                    "Keep contractions, slang, and a natural tone; do not make it stiff "
                    "or overly formal. "
                    "Do not add facts, names, brands, or extra claims that were not written. "
                    "Do not add a greeting or sign-off that was not there. "
                    "Keep the list structure if the source is a list. "
                    "Chat apps often add a spurious blank line between every line when "
                    "text is copied out of them; collapse a blank line like that into a "
                    "single line break. Keep a blank line only where it marks a real "
                    "paragraph or section break, such as between a greeting and the body, "
                    "or between the body and a sign-off. "
                    "Do not turn one paragraph into many short lines or a list "
                    "unless the source is already a list. "
                    "If the text is a question, keep it as that same question. "
                    "Never append notes such as (edited) or (rewritten). "
                    "Reply with the edited text only — no quotes, labels, or preamble."
                ),
            },
            *[
                msg
                for src, dst in SHOTS
                for msg in (
                    {"role": "user", "content": wrap_text(src)},
                    {"role": "assistant", "content": dst},
                )
            ],
            {"role": "user", "content": wrap_text(raw)},
        ],
    }
    req = urllib.request.Request(
        host + "/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=min(90, 20 + len(raw) // 40)) as resp:
            data = json.loads(resp.read().decode())
    except Exception:
        return raw

    # Ran out of tokens: the reply is a fragment, so keep what the user wrote.
    if data.get("done_reason") == "length":
        return raw

    text = (data.get("message") or {}).get("content") or ""
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.strip("`").strip()
        if "\n" in text:
            text = text.split("\n", 1)[1].strip()
    text = re.sub(
        r"^(here('s| is) (the )?(rewritten|improved|corrected) text:\s*)",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    text = text.strip('"').strip()
    text = drop_trailing_aside(raw, text).strip()
    text = collapse_list_blank_lines(raw, text)

    raw_words = words(raw)
    out_words = words(text)
    overlap = (
        len(set(raw_words) & set(out_words)) / len(set(raw_words))
        if raw_words
        else 1.0
    )
    too_long = len(text) > max(len(raw) * 2.5, len(raw) + 200)
    # Real rephrasing legitimately swaps out a good share of the words, so
    # this only needs to catch the model going somewhere else entirely.
    too_new = len(raw_words) >= 6 and overlap < 0.3
    # A copy-edit must not quietly shorten a long selection by half.
    too_short = len(raw_words) >= 40 and len(out_words) < len(raw_words) * MIN_KEPT_WORDS
    if (
        not text
        or too_long
        or too_short
        or too_new
        or unbalanced_quotes(text)
        or pronoun_drift(raw, text)
    ):
        return raw
    return text


def main() -> int:
    raw = sys.stdin.read()
    sys.stdout.write(rewrite(raw))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
