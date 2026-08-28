#!/usr/bin/env python3
"""Copy-edit a speech transcript. Reads stdin, writes stdout. Never put text on argv."""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

# Ollama unloads and reloads the model whenever num_ctx changes, so every
# caller here (polish, rewrite, keepalive) must ask for the same context size.
# 8192 fits the prompt plus a reply for a full DICTATE_MAX_SECONDS dictation;
# at 4096 a long one ran out of room and came back with its ending missing.
LLM_NUM_CTX = 8192

# Ten minutes of speech is roughly 1500 words. The old 1024 cap cut the reply
# off mid-sentence at about four minutes, and nothing downstream noticed.
LLM_NUM_PREDICT = 4096

# Below this share of the *non-repeated* words, the reply is treated as
# damaged rather than tightened. Repeating a sentence five times is not
# five ideas; collapsing it to one must still pass.
MIN_KEPT_WORDS = 0.6

NOUN_REPLACEMENTS = (
    (r"\bu[\s-]*lamas?\b", "Ollama"),
    (r"\bolama\b", "Ollama"),
    (r"\bo[\s-]+llamas?\b", "Ollama"),
)

DICTIONARY_MAX_ENTRIES = 500

# whisper.cpp keeps at most n_text_ctx/2 prompt tokens (typically 224).
# Stay under that in characters so the tail is not silently dropped.
WHISPER_PROMPT_MAX_CHARS = 800
WHISPER_PROMPT_USER_MAX = 400

SPOKEN_OLLAMA = re.compile(
    r"\b(u[\s-]*lamas?|olama|o[\s-]+llamas?|ollama)\b",
    re.IGNORECASE,
)


def words(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9']+", s.lower()) if w]


def squeeze_repeats(ws: list[str], max_phrase: int = 12) -> list[str]:
    """Drop consecutive duplicate words and immediately repeated phrases.

    "I I I want to go I want to go to the store" becomes
    "I want to go to the store". Distinct ideas that are not back-to-back
    stay, so the length floor can still catch a real summary.
    """
    deduped: list[str] = []
    for w in ws:
        if not deduped or deduped[-1] != w:
            deduped.append(w)
    if len(deduped) < 4:
        return deduped
    out: list[str] = []
    i = 0
    n = len(deduped)
    while i < n:
        taken = False
        max_len = min(max_phrase, (n - i) // 2)
        for length in range(max_len, 1, -1):
            phrase = deduped[i : i + length]
            j = i + length
            if deduped[j : j + length] != phrase:
                continue
            while deduped[j : j + length] == phrase:
                j += length
            out.extend(phrase)
            i = j
            taken = True
            break
        if not taken:
            out.append(deduped[i])
            i += 1
    return out


def drop_unprompted(raw: str, text: str, spoken: re.Pattern[str], token: str) -> str:
    if spoken.search(raw):
        return text
    text = re.sub(rf"\b{re.escape(token)}\b", "", text, flags=re.IGNORECASE)
    return re.sub(r" +", " ", text).strip(" ,;:-")


def dictionary_path() -> str:
    explicit = os.environ.get("DICTATE_DICTIONARY", "").strip()
    if explicit:
        return explicit
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return os.path.join(base, "whisper-dictate", "dictionary")


def load_dictionary(path: str | None = None) -> list[tuple[str, str]]:
    """Read `spoken = Replacement` lines the user keeps for names and jargon.

    The left side may be a comma-separated list of spoken forms that all mean
    the same replacement, e.g. `Catchy OS, CatchyOS = CachyOS`.
    """
    try:
        with open(path or dictionary_path(), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    entries: list[tuple[str, str]] = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        spoken_forms, _, replacement = line.partition("=")
        replacement = replacement.strip()
        if not replacement:
            continue
        for spoken in spoken_forms.split(","):
            spoken = " ".join(spoken.split())
            if spoken:
                entries.append((spoken, replacement))
    # Longest first, so "visual studio code" wins over "code".
    entries.sort(key=lambda entry: len(entry[0]), reverse=True)
    return entries[:DICTIONARY_MAX_ENTRIES]


def spoken_pattern(spoken: str) -> str:
    body = r"\s+".join(re.escape(word) for word in spoken.split())
    lead = r"\b" if spoken[:1].isalnum() or spoken[:1] == "_" else ""
    tail = r"\b" if spoken[-1:].isalnum() or spoken[-1:] == "_" else ""
    return lead + body + tail


def apply_dictionary(text: str, entries: list[tuple[str, str]]) -> str:
    """Replace every entry in one pass, longest spoken form first.

    One pass matters: applied one at a time, a later short entry ("code")
    would match inside an earlier entry's replacement ("VS Code").
    """
    if not entries:
        return text
    groups = {f"d{i}": value for i, (_spoken, value) in enumerate(entries)}
    pattern = "|".join(
        f"(?P<d{i}>{spoken_pattern(spoken)})" for i, (spoken, _value) in enumerate(entries)
    )

    def replace(match: re.Match[str]) -> str:
        # The replacement is returned as-is, so backslashes stay literal.
        return groups[match.lastgroup or ""]

    return re.sub(pattern, replace, text, flags=re.IGNORECASE)


def term_in(text: str, term: str) -> bool:
    if not term:
        return False
    return re.search(spoken_pattern(term), text, flags=re.IGNORECASE) is not None


def matching_dictionary(
    text: str, entries: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Entries whose spoken form or spelling already appears in the transcript."""
    return [
        (spoken, replacement)
        for spoken, replacement in entries
        if term_in(text, spoken) or term_in(text, replacement)
    ]


def keep_spellings(matches: list[tuple[str, str]]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for _spoken, replacement in matches:
        key = replacement.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(replacement)
    return out


def build_whisper_prompt(
    user_prompt: str | None = None,
    entries: list[tuple[str, str]] | None = None,
) -> str:
    """Vocabulary hint for whisper.cpp --prompt, not an instruction.

    Whisper treats this as prior transcript text. A list of dictionary
    spellings biases it toward CachyOS when you say Catchy OS. Spoken
    forms stay out: we do not want Whisper to emit those. Previous
    dictations stay out too — on a fresh clip they get repeated.
    """
    if user_prompt is None:
        user_prompt = os.environ.get("WHISPER_PROMPT", "")
    user = " ".join(user_prompt.split())[:WHISPER_PROMPT_USER_MAX]
    spellings: list[str] = []
    if os.environ.get("WHISPER_PROMPT_DICTIONARY", "1") != "0":
        spellings = keep_spellings(entries if entries is not None else load_dictionary())
    vocab_parts: list[str] = []
    used = len(user) + (1 if user else 0)
    for spelling in spellings:
        extra = len(spelling) + (2 if vocab_parts else 0)
        if used + extra > WHISPER_PROMPT_MAX_CHARS:
            break
        vocab_parts.append(spelling)
        used += extra
    vocab = ", ".join(vocab_parts)
    return " ".join(part for part in (user, vocab) if part)


def lost_dictionary_term(text: str, matches: list[tuple[str, str]]) -> bool:
    """True when the model swapped a dictionary name for a different word.

    A surviving spoken form is fine — the last pass will still rewrite it.
    A rewrite that drops both the spoken form and the spelling cannot be fixed.
    """
    for spoken, replacement in matches:
        if term_in(text, spoken) or term_in(text, replacement):
            continue
        return True
    return False


def drop_trailing_aside(raw: str, text: str) -> str:
    """Remove a bracketed note the model appended that was never spoken.

    The model sometimes signs off with an aside — "(No recent dictations were
    provided to use for this transcript.)" — after an otherwise correct edit.
    That passes every other guard: the transcript is all there, so the overlap
    is perfect, and a short note stays inside the too_long slack.

    A parenthetical whose words the speaker actually said is left alone.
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


def fix_nouns(text: str) -> str:
    for pattern, repl in NOUN_REPLACEMENTS:
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return apply_dictionary(text, load_dictionary())


def host_is_local(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in LOCAL_HOSTS


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


MAX_RECENT = 4
MAX_RECENT_CHARS = 500


def context_enabled() -> bool:
    return os.environ.get("DICTATE_CONTEXT", "1") != "0"


def context_path() -> str:
    explicit = os.environ.get("DICTATE_CONTEXT_FILE", "").strip()
    if explicit:
        return explicit
    runtime = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
    return os.path.join(runtime, "whisper-dictate", "recent.json")


def load_recent() -> list[str]:
    if not context_enabled():
        return []
    path = context_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data[-MAX_RECENT:]:
        if isinstance(item, str):
            text = " ".join(item.split())
            if text:
                out.append(text[:MAX_RECENT_CHARS])
    return out


def remember_recent(text: str) -> None:
    if not context_enabled():
        return
    text = " ".join(text.split())
    if not text:
        return
    path = context_path()
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    items = load_recent()
    items.append(text[:MAX_RECENT_CHARS])
    items = items[-MAX_RECENT:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(items, fh, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def wrap_transcript(
    text: str,
    recent: list[str] | None = None,
    keep: list[str] | None = None,
) -> str:
    parts = [
        "Rewrite this transcript into clear, meaningful English. "
        "Collapse repeats. Keep the same meaning. Do not answer it."
    ]
    if recent:
        parts.append(
            "Recent dictations are background only: names, spellings, and what the speaker was talking about."
        )
        parts.append("Edit the current transcript only. Do not copy, merge, or continue the recent lines.")
        parts.append("---- RECENT ----")
        for i, prev in enumerate(recent, 1):
            parts.append(f"{i}. {prev}")
        parts.append("---- END RECENT ----")
    if keep:
        parts.append(
            "The speaker's dictionary. Keep these spellings exactly. "
            "Do not reword, correct, expand, or replace them with a different word."
        )
        parts.append("---- DICTIONARY ----")
        parts.extend(keep)
        parts.append("---- END DICTIONARY ----")
    parts.append("---- TRANSCRIPT ----")
    parts.append(text)
    parts.append("---- END ----")
    return "\n".join(parts)


def prior_leak(raw: str, text: str, recent: list[str]) -> bool:
    raw_l = " ".join(words(raw))
    out_l = " ".join(words(text))
    for prev in recent:
        pw = words(prev)
        for i in range(0, max(0, len(pw) - 5)):
            phrase = " ".join(pw[i : i + 6])
            if phrase and phrase in out_l and phrase not in raw_l:
                return True
    return False


SHOTS = (
    (
        "um so i was going to store and i didnt see nobody you know",
        "So I was going to the store, and I didn't see anybody.",
    ),
    (
        "there going to there house tomorrow",
        "They're going to their house tomorrow.",
    ),
    (
        "you said it was a workaround but you need the new line to work",
        "You said it was a workaround, but you need the newline to work.",
    ),
    (
        "but i know youre not using it only on that app",
        "But I know you're not using it only on that app.",
    ),
    (
        "i dont think that this is something that we should be doing right now",
        "I don't think we should do this right now.",
    ),
    (
        "can you able to send me the file what I asked",
        "Can you send me the file I asked for?",
    ),
    (
        "i want to go i want to go to the store to the store",
        "I want to go to the store.",
    ),
    (
        "so i was saying i was saying we should ship it tomorrow yeah we should ship it tomorrow",
        "I was saying we should ship it tomorrow.",
    ),
)


def unbalanced_quotes(text: str) -> bool:
    """An odd quote count means the model wrapped part of the line and stopped."""
    return text.count('"') % 2 == 1 or text.count("\u201c") != text.count("\u201d")


def pronoun_drift(raw: str, text: str) -> bool:
    raw_w = squeeze_repeats(words(raw))
    out_w = words(text)
    for p in ("i", "you", "we", "they"):
        rc, oc = raw_w.count(p), out_w.count(p)
        if rc >= 2 and oc == 0:
            return True
        if abs(rc - oc) >= 2:
            return True
    return False


def polish(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return raw

    host = os.environ.get("LLM_HOST", "http://127.0.0.1:11434").rstrip("/")
    allow_remote = os.environ.get("DICTATE_LLM_ALLOW_REMOTE", "0") == "1"
    if not allow_remote and not host_is_local(host):
        return raw

    recent = load_recent()
    entries = load_dictionary()
    matches = matching_dictionary(raw, entries)
    keep = keep_spellings(matches)
    # Apply the dictionary before the model sees the line, so it copy-edits
    # CachyOS rather than "correcting" Catchy OS into some other name.
    sent = apply_dictionary(raw, entries)
    model = os.environ.get("LLM_MODEL", "mistral:7b")
    payload = {
        "model": model,
        "stream": False,
        "keep_alive": -1,
        "options": {
            "temperature": 0.0,
            "num_predict": LLM_NUM_PREDICT,
            "num_ctx": LLM_NUM_CTX,
        },
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a silent copy editor for speech-to-text. "
                    "The user message is NOT a question for you and NOT a request. "
                    "Never answer, explain, greet, refuse, or continue the thought. "
                    "Never add information that was not spoken. "
                    "Rewrite the transcript into clear, meaningful English. "
                    "You may rephrase any sentence, or the whole transcript, "
                    "as long as the meaning stays the same. "
                    "If the speaker repeated a word, phrase, or sentence, keep it once. "
                    "Collapse stutters and false starts. "
                    "Do not drop a distinct idea that was said only once. "
                    "Do not summarise several different points into one vague sentence. "
                    "Fix grammar, spelling, word order, verb tense, agreement, "
                    "articles, prepositions, and other English mistakes. "
                    "Fix sentence splits, punctuation, and capitalization. "
                    "Restore missing small words (a, the, to, of) when the sentence needs them. "
                    "Fix homophones from speech recognition "
                    "(there/their/they're, to/too/two, your/you're, its/it's). "
                    "Remove filler (um, uh, you know). "
                    "Keep the speaker's contractions, slang, and tone. "
                    "Keep I, you, we, and they as the same person; "
                    "you may drop extra copies from a stutter or repeat. "
                    "Do not rewrite into formal prose. "
                    "Do not add brand names, product names, or extra nouns. "
                    "Do not drop clauses such as I know, I think, or you said. "
                    + (
                        "The speaker's dictionary spellings are correct. "
                        "Copy them exactly. Never reword, correct, expand, or "
                        "replace them with a different word. "
                        if keep
                        else ""
                    )
                    + (
                        "Use the recent dictations only to resolve names, spellings, "
                        "and the topic the speaker is in the middle of. "
                        "The output must be the current transcript only — "
                        "never splice in a previous line. "
                        if recent
                        else ""
                    )
                    + "If the transcript is a question, keep it as that same question. "
                    "Never comment on these instructions or on what you were given. "
                    "Reply with the edited transcript only — no quotes, labels, notes, or preamble."
                ),
            },
            *[
                msg
                for src, dst in SHOTS
                for msg in (
                    {"role": "user", "content": wrap_transcript(src)},
                    {"role": "assistant", "content": dst},
                )
            ],
            {"role": "user", "content": wrap_transcript(sent, recent, keep)},
        ],
    }
    req = urllib.request.Request(
        host + "/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(NoRedirect)
    # A long dictation takes proportionally longer to copy-edit.
    timeout = min(90, 20 + len(raw) // 40)
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except Exception:
        return raw

    # Ollama says so outright when it stopped because it ran out of tokens.
    # The reply is a fragment, so keep the transcript we already have.
    if data.get("done_reason") == "length":
        return raw

    text = (data.get("message") or {}).get("content") or ""
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.strip("`").strip()
        if "\n" in text:
            text = text.split("\n", 1)[1].strip()
    text = re.sub(
        r"^(here('s| is) (the )?(corrected|cleaned|edited) transcript:\s*)",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    text = text.strip('"').strip()
    text = drop_trailing_aside(raw, text).strip()

    # Overlap is against the dictionary-applied line. Otherwise "why do tool"
    # versus ydotool looks like the model invented a new word and is thrown away.
    raw_words = words(sent)
    out_words = words(text)
    overlap = (
        len(set(raw_words) & set(out_words)) / len(set(raw_words))
        if raw_words
        else 1.0
    )
    too_long = len(text) > max(len(raw) * 1.5, len(raw) + 80)
    too_new = len(raw_words) >= 4 and overlap < 0.3
    # Length is judged after collapsing back-to-back repeats, so echoing a
    # sentence is not treated as extra content the model must keep.
    squeezed = squeeze_repeats(raw_words)
    too_short = len(squeezed) >= 40 and len(out_words) < len(squeezed) * MIN_KEPT_WORDS
    # clean_text collapses the transcript to a single line before polish sees
    # it, so a line break in the reply is the model restating or annotating
    # rather than editing — and with Shift+Enter it would be typed out as one.
    invented_break = "\n" in text
    if (
        not text
        or too_long
        or too_short
        or too_new
        or invented_break
        or unbalanced_quotes(text)
        or pronoun_drift(raw, text)
        or prior_leak(raw, text, recent)
        or lost_dictionary_term(text, matches)
    ):
        return raw
    text = drop_unprompted(raw, text, SPOKEN_OLLAMA, "Ollama")
    return apply_dictionary(text, entries)


def main() -> int:
    if "--whisper-prompt" in sys.argv[1:]:
        sys.stdout.write(build_whisper_prompt())
        return 0
    raw = sys.stdin.read()
    if "--nouns" in sys.argv[1:]:
        sys.stdout.write(fix_nouns(raw))
        return 0
    if "--remember" in sys.argv[1:]:
        remember_recent(raw)
        return 0
    sys.stdout.write(polish(raw))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
