"""Rewrite has the same job as polish: never invent, never change who is speaking."""
from __future__ import annotations


def test_pronoun_drift_flags_a_dropped_speaker(rewrite_mod):
    assert rewrite_mod.pronoun_drift(
        "i think i can do it and i will tell you",
        "The task will be done and an update will follow.",
    )


def test_pronoun_drift_allows_a_faithful_edit(rewrite_mod):
    assert not rewrite_mod.pronoun_drift(
        "i think i can do it and i will tell you",
        "I think I can do it, and I will tell you.",
    )


def test_shares_the_context_size_with_polish(rewrite_mod, polish_mod):
    assert rewrite_mod.LLM_NUM_CTX == polish_mod.LLM_NUM_CTX


def test_a_blank_line_the_model_added_between_tight_bullets_is_removed(rewrite_mod):
    raw = "Hello:\n\n• one\n• two\n• three\n\nBye."
    out = "Hello:\n\n• one\n\n• two\n\n• three\n\nBye."
    assert rewrite_mod.collapse_list_blank_lines(raw, out) == raw


def test_a_bullet_list_already_spaced_in_the_source_is_left_alone(rewrite_mod):
    raw = "• one\n\n• two\n\n• three"
    out = "• one\n\n• two\n\n• three"
    assert rewrite_mod.collapse_list_blank_lines(raw, out) == out


def test_a_chat_apps_spurious_blank_line_after_every_line_is_detected(rewrite_mod):
    doubled = "Hello there:\n\n• one\n\n• two\n\n• three\n\nBye."
    assert rewrite_mod.globally_double_spaced(doubled)
    assert rewrite_mod.undouble_line_spacing(doubled) == (
        "Hello there:\n• one\n• two\n• three\nBye."
    )


def test_a_single_deliberate_paragraph_break_is_not_flagged_as_doubled(rewrite_mod):
    assert not rewrite_mod.globally_double_spaced("first para\n\nsecond para")
