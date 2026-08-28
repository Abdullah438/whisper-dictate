"""The user dictionary is the last pass, so it has to win over the model."""
from __future__ import annotations


def write(tmp_path, body: str) -> str:
    path = tmp_path / "dictionary"
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_reads_entries_and_ignores_comments(polish_mod, tmp_path):
    path = write(tmp_path, "# a comment\n\nkubernetes = Kubernetes\nnot an entry\n")
    assert polish_mod.load_dictionary(path) == [("kubernetes", "Kubernetes")]


def test_replaces_case_insensitively_on_word_boundaries(polish_mod, tmp_path):
    entries = polish_mod.load_dictionary(write(tmp_path, "pipe wire = PipeWire\n"))
    assert polish_mod.apply_dictionary("the Pipe Wire daemon", entries) == "the PipeWire daemon"
    # Not inside another word.
    assert polish_mod.apply_dictionary("pipewired", entries) == "pipewired"


def test_longest_entry_wins(polish_mod, tmp_path):
    entries = polish_mod.load_dictionary(
        write(tmp_path, "code = code\nvisual studio code = VS Code\n")
    )
    assert polish_mod.apply_dictionary("open visual studio code", entries) == "open VS Code"


def test_a_short_entry_does_not_eat_a_longer_replacement(polish_mod, tmp_path):
    """Applied one at a time, "code" would rewrite the "Code" in "VS Code"."""
    entries = polish_mod.load_dictionary(
        write(tmp_path, "code = code\nvisual studio code = VS Code\n")
    )
    assert polish_mod.apply_dictionary("open Visual Studio Code now", entries) == "open VS Code now"


def test_replacement_backslashes_are_literal(polish_mod, tmp_path):
    entries = polish_mod.load_dictionary(write(tmp_path, r"back slash = \1 \n"))
    assert polish_mod.apply_dictionary("a back slash here", entries) == r"a \1 \n here"


def test_comma_separated_spoken_forms_share_one_replacement(polish_mod, tmp_path):
    entries = polish_mod.load_dictionary(
        write(tmp_path, "Catchy OS, CatchyOS = CachyOS\n")
    )
    assert entries == [("Catchy OS", "CachyOS"), ("CatchyOS", "CachyOS")]
    assert polish_mod.apply_dictionary("I installed Catchy OS and CatchyOS", entries) == (
        "I installed CachyOS and CachyOS"
    )


def test_comma_separated_forms_ignore_stray_whitespace(polish_mod, tmp_path):
    entries = polish_mod.load_dictionary(
        write(tmp_path, "Omarchi ,  Omarji ,, = OmarchyOS\n")
    )
    assert entries == [("Omarchi", "OmarchyOS"), ("Omarji", "OmarchyOS")]


def test_missing_file_is_not_an_error(polish_mod, tmp_path):
    assert polish_mod.load_dictionary(str(tmp_path / "nope")) == []


def test_fix_nouns_applies_builtins_then_the_dictionary(polish_mod, tmp_path, monkeypatch):
    monkeypatch.setenv("DICTATE_DICTIONARY", write(tmp_path, "why do tool = ydotool\n"))
    out = polish_mod.fix_nouns("u lama types with why do tool")
    assert out == "Ollama types with ydotool"


def test_matching_dictionary_finds_spoken_forms_and_spellings(polish_mod):
    entries = [("Catchy OS", "CachyOS"), ("why do tool", "ydotool")]
    assert polish_mod.matching_dictionary("I installed Catchy OS", entries) == [
        ("Catchy OS", "CachyOS")
    ]
    assert polish_mod.matching_dictionary("I installed CachyOS", entries) == [
        ("Catchy OS", "CachyOS")
    ]
    assert polish_mod.matching_dictionary("nothing here", entries) == []


def test_keep_spellings_are_unique(polish_mod):
    matches = [("Catchy OS", "CachyOS"), ("CatchyOS", "CachyOS"), ("why do tool", "ydotool")]
    assert polish_mod.keep_spellings(matches) == ["CachyOS", "ydotool"]


def test_lost_dictionary_term_ignores_a_surviving_spoken_form(polish_mod):
    matches = [("Catchy OS", "CachyOS")]
    assert not polish_mod.lost_dictionary_term("I installed Catchy OS yesterday.", matches)
    assert not polish_mod.lost_dictionary_term("I installed CachyOS yesterday.", matches)
    assert polish_mod.lost_dictionary_term("I installed a Linux distro yesterday.", matches)


def test_whisper_prompt_lists_spellings_not_spoken_forms(polish_mod, monkeypatch):
    monkeypatch.delenv("WHISPER_PROMPT_DICTIONARY", raising=False)
    entries = [
        ("Catchy OS", "CachyOS"),
        ("CatchyOS", "CachyOS"),
        ("why do tool", "ydotool"),
    ]
    prompt = polish_mod.build_whisper_prompt(user_prompt="", entries=entries)
    assert "CachyOS" in prompt
    assert "ydotool" in prompt
    assert prompt.count("CachyOS") == 1
    assert "Catchy OS" not in prompt
    assert "why do tool" not in prompt


def test_whisper_prompt_keeps_user_text_in_front(polish_mod, monkeypatch):
    monkeypatch.delenv("WHISPER_PROMPT_DICTIONARY", raising=False)
    prompt = polish_mod.build_whisper_prompt(
        user_prompt="technical dictation",
        entries=[("Catchy OS", "CachyOS")],
    )
    assert prompt.startswith("technical dictation")
    assert "CachyOS" in prompt


def test_whisper_prompt_can_skip_the_dictionary(polish_mod, monkeypatch):
    monkeypatch.setenv("WHISPER_PROMPT_DICTIONARY", "0")
    prompt = polish_mod.build_whisper_prompt(
        user_prompt="hello",
        entries=[("Catchy OS", "CachyOS")],
    )
    assert prompt == "hello"


def test_whisper_prompt_is_empty_without_vocab_or_user(polish_mod, monkeypatch):
    monkeypatch.setenv("WHISPER_PROMPT_DICTIONARY", "0")
    assert polish_mod.build_whisper_prompt(user_prompt="", entries=[]) == ""


def test_whisper_prompt_fits_the_token_budget(polish_mod, monkeypatch):
    monkeypatch.delenv("WHISPER_PROMPT_DICTIONARY", raising=False)
    entries = [(f"spoken{i}", f"ReplacementName{i:04d}Longish") for i in range(200)]
    prompt = polish_mod.build_whisper_prompt(user_prompt="", entries=entries)
    assert len(prompt) <= polish_mod.WHISPER_PROMPT_MAX_CHARS
    assert "ReplacementName0000" in prompt
