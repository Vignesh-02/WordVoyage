import json
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from wordvoyage.generate.claude_writer import MAX_PROMPT_EXCLUSIONS, generate_word_payload
from wordvoyage.generate.language_rotation import (
    language_for_date,
    matches_rotation_language,
    validate_language,
)


def test_full_cycle_and_repeat():
    expected = ["Spanish", "Japanese", "Brazilian Portuguese", "French",
                "Korean", "Italian", "German", "English"]
    start = date(2026, 10, 6)
    assert [language_for_date(start + timedelta(days=i)) for i in range(16)] == expected * 2
    assert language_for_date(start - timedelta(days=1)) == "English"


def test_rotation_continues_across_year_and_leap_day():
    for day in (date(2026, 12, 31), date(2028, 2, 28), date(2028, 2, 29)):
        assert language_for_date(day) == language_for_date(day + timedelta(days=8))
        assert language_for_date(day) != language_for_date(day + timedelta(days=1))


@pytest.mark.parametrize("label,expected", [
    (" japanese ", "Japanese"),
    ("Portuguese (Brazil)", "Brazilian Portuguese"),
    ("English with foreign origins", "English"),
])
def test_normalizes_supported_labels(label, expected):
    payload = {"language": label}
    assert validate_language(payload, expected) is None
    assert payload["language"] == expected


@pytest.mark.parametrize("label", ["German", "Japanese and German", "", None])
def test_rejects_wrong_or_ambiguous_language(label):
    assert validate_language({"language": label}, "Japanese")


def payload(language="Spanish", word="sobremesa"):
    return dict(word=word, language=language, transliteration=word,
                pronunciation="soh-breh-MEH-sah", meaning="Time at the table after a meal.",
                etymology="From sobre and mesa.", usage_example_native="Seguimos de sobremesa.",
                usage_example_translation="We stayed at the table after the meal.",
                usage_example_english_with_word="We enjoyed a long sobremesa.", caption="Today's word.")


def fake_api(monkeypatch, responses):
    create = Mock(side_effect=[SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(p))])
                               for p in responses])
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(
        Anthropic=lambda **kwargs: SimpleNamespace(messages=SimpleNamespace(create=create))))
    return create


def test_wrong_language_retries_with_same_language_and_history(monkeypatch):
    create = fake_api(monkeypatch, [payload("German"), payload("Spanish")])
    result = generate_word_payload(date(2026, 10, 6), "test-key", "test-model",
                                   allow_fallback=False, excluded_words=["añoranza"])
    assert result["language"] == "Spanish"
    assert create.call_count == 2
    for call in create.call_args_list:
        prompt = call.kwargs["messages"][0]["content"]
        assert "Today's language: Spanish." in prompt
        assert "Excluded words (already used): añoranza" in prompt
        assert "Priority languages:" not in prompt


def test_wrong_language_exhausts_retries_without_returning_content(monkeypatch):
    create = fake_api(monkeypatch, [payload("German")] * 3)
    with pytest.raises(RuntimeError, match="Language mismatch: expected Spanish"):
        generate_word_payload(date(2026, 10, 6), "test-key", "test-model", allow_fallback=False)
    assert create.call_count == 3


def test_main_job_uses_local_date_and_keeps_duplicate_protection(monkeypatch, tmp_path):
    from wordvoyage.jobs import main_reveal

    # UTC October 7 is still October 6 in New York: Spanish, not Japanese.
    create = fake_api(monkeypatch, [payload(word="oldword"), payload()])
    monkeypatch.setattr(main_reveal, "load_used_word_history", lambda *a, **kw: [("oldword", "Spanish")])
    monkeypatch.setattr(main_reveal, "render_card_image", lambda **kw: (tmp_path / "card.png", "sunset"))
    publish = Mock()
    claim = Mock()
    monkeypatch.setattr(main_reveal, "post_with_image", publish)
    monkeypatch.setattr(main_reveal, "claim_word_if_new", claim)
    settings = SimpleNamespace(timezone=ZoneInfo("America/New_York"), output_dir=tmp_path,
                               database_url="", claude_api_key="test-key", claude_model="test-model",
                               allow_curated_fallback=False, posting_enabled=False,
                               dry_run=True, card_theme="sunset")
    main_reveal.run_main_reveal_job(settings, datetime(2026, 10, 7, 1, tzinfo=timezone.utc))
    assert create.call_count == 2
    for call in create.call_args_list:
        assert "Today's language: Spanish." in call.kwargs["messages"][0]["content"]
    log = json.loads((tmp_path / "2026-10-06/main_reveal/intended_post_main_reveal.json").read_text())
    assert log["target_language"] == "Spanish"
    assert log["word"] == "sobremesa"
    publish.assert_not_called()
    claim.assert_not_called()


def test_thinking_blocks_are_skipped(monkeypatch):
    create = fake_api(monkeypatch, [])
    text = json.dumps(payload())
    create.side_effect = [SimpleNamespace(stop_reason="end_turn", content=[
        SimpleNamespace(type="thinking", thinking="Not answer text"),
        SimpleNamespace(type="text", text=text[:30]),
        SimpleNamespace(type="text", text=text[30:]),
    ])]
    result = generate_word_payload(date(2026, 10, 6), "key", "model", allow_fallback=False)
    assert result["word"] == "sobremesa"
    assert create.call_args.kwargs["max_tokens"] == 2048


@pytest.mark.parametrize("stop_reason,blocks,error", [
    ("max_tokens", [SimpleNamespace(type="text", text=json.dumps(payload()))], "truncated"),
    ("end_turn", [SimpleNamespace(type="thinking", thinking="internal")], "no text blocks"),
    ("end_turn", [], "no text blocks"),
])
def test_incomplete_responses_are_rejected(monkeypatch, stop_reason, blocks, error):
    create = fake_api(monkeypatch, [])
    create.side_effect = [SimpleNamespace(stop_reason=stop_reason, content=blocks)]
    with pytest.raises(RuntimeError, match=error):
        generate_word_payload(date(2026, 10, 6), "key", "model",
                              allow_fallback=False, max_attempts=1)


def test_retry_feedback_survives_large_history_and_validation_retry(monkeypatch):
    history = [f"old{i}" for i in range(MAX_PROMPT_EXCLUSIONS + 50)] + ["sobremesa", "SOBREMESA"]
    rejected = ["sobremesa", "  Sobremesa  "]
    create = fake_api(monkeypatch, [payload("German"), payload(word="newword")])
    generate_word_payload(date(2026, 10, 6), "key", "model", allow_fallback=False,
                          excluded_words=history, rejected_words=rejected)
    for call in create.call_args_list:
        prompt = call.kwargs["messages"][0]["content"]
        exclusions = prompt.split("Excluded words (already used): ")[1].splitlines()[0].split(", ")
        assert exclusions[0] == "sobremesa"
        assert len(exclusions) == MAX_PROMPT_EXCLUSIONS
        assert len({w.casefold() for w in exclusions}) == MAX_PROMPT_EXCLUSIONS
        assert "Retry feedback:" in prompt
        assert "Choose a different, attested Spanish word" in prompt
    assert history[-2:] == ["sobremesa", "SOBREMESA"]
    assert rejected == ["sobremesa", "  Sobremesa  "]


@pytest.mark.parametrize("source", ["history", "database"])
def test_duplicate_feedback_and_audit_log_in_main_job(monkeypatch, tmp_path, source):
    from wordvoyage.jobs import main_reveal

    history = [(f"old{i}", "Spanish") for i in range(250)]
    if source == "history":
        history.append(("repeated", "Spanish"))
    create = fake_api(monkeypatch, [payload(word="repeated"), payload(word=" REPEATED "), payload()])
    monkeypatch.setattr(main_reveal, "load_used_word_history", lambda *a, **kw: history)
    monkeypatch.setattr(main_reveal, "render_card_image", lambda **kw: (tmp_path / "card.png", "sunset"))
    claim = Mock(side_effect=[False, True])
    publish = Mock(return_value={"uri": "at://test/post/1", "cid": "test"})
    monkeypatch.setattr(main_reveal, "claim_word_if_new", claim)
    monkeypatch.setattr(main_reveal, "post_with_image", publish)
    live = source == "database"
    settings = SimpleNamespace(timezone=ZoneInfo("America/New_York"), output_dir=tmp_path,
        database_url="mock-db" if live else "", claude_api_key="key", claude_model="model",
        allow_curated_fallback=False, posting_enabled=live, dry_run=not live, card_theme="sunset",
        bluesky_handle="test", bluesky_app_password="test")
    main_reveal.run_main_reveal_job(settings, datetime(2026, 10, 6, 17, tzinfo=timezone.utc))
    prompts = [c.kwargs["messages"][0]["content"] for c in create.call_args_list]
    assert "Retry feedback:" not in prompts[0]
    assert "Excluded words (already used): repeated, old0" in prompts[1]
    assert 'Rejected choices in this run (newest first): ["repeated"]' in prompts[1]
    assert 'Rejected choices in this run (newest first): ["REPEATED"]' in prompts[2]
    logs = [json.loads(line) for line in (tmp_path / "2026-10-06/main_reveal/duplicate_rejections.jsonl").read_text().splitlines()]
    assert [r["word"] for r in logs] == ["repeated", "REPEATED"]
    assert logs[0]["reason"] == f"{source}_duplicate"
    assert logs[1]["reason"] == "history_duplicate"
    assert [r["attempt"] for r in logs] == [1, 2]
    assert all(r["model"] == "model" and r["target_language"] == "Spanish" for r in logs)
    if live:
        assert claim.call_count == 2
        publish.assert_called_once()
        assert "sobremesa" in publish.call_args.kwargs["caption"]
    else:
        claim.assert_not_called()
        publish.assert_not_called()


def test_duplicate_exhaustion_logs_every_attempt_without_publishing(monkeypatch, tmp_path):
    from wordvoyage.jobs import main_reveal

    create = fake_api(monkeypatch, [payload()] * 20)
    monkeypatch.setattr(main_reveal, "load_used_word_history", lambda *a, **kw: [("sobremesa", "Spanish")])
    publish, render = Mock(), Mock()
    monkeypatch.setattr(main_reveal, "post_with_image", publish)
    monkeypatch.setattr(main_reveal, "render_card_image", render)
    settings = SimpleNamespace(timezone=ZoneInfo("America/New_York"), output_dir=tmp_path,
        database_url="", claude_api_key="key", claude_model="model", allow_curated_fallback=False,
        posting_enabled=False, dry_run=True)
    directory = tmp_path / "2026-10-06/main_reveal"
    directory.mkdir(parents=True)
    log = directory / "duplicate_rejections.jsonl"
    log.write_text('{"previous_run": true}\n')
    with pytest.raises(RuntimeError, match="new unique word"):
        main_reveal.run_main_reveal_job(settings, datetime(2026, 10, 6, 17, tzinfo=timezone.utc))
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert entries[0] == {"previous_run": True}
    assert [r["attempt"] for r in entries[1:]] == list(range(1, 21))
    assert create.call_count == 20
    publish.assert_not_called()
    render.assert_not_called()


@pytest.mark.parametrize("label,target,expected", [
    ("German", "German", True),
    ("english with Greek origins", "English", True),
    ("Latin (English heritage)", "English", True),
    ("Portuguese (Brazil)", "Brazilian Portuguese", True),
    ("Brazilian Portuguese", "Brazilian Portuguese", True),
    ("Sanskrit", "Japanese", False),
    ("", "German", False),
    (None, "German", False),
])
def test_matches_rotation_language(label, target, expected):
    assert matches_rotation_language(label, target) is expected


def test_prompt_lists_every_past_word_in_todays_language(monkeypatch, tmp_path):
    """Old famous words must stay in the prompt however long the history grows."""
    from wordvoyage.jobs import main_reveal

    # 2026-10-12 is a German day. Newest first: 600 Spanish words, then the
    # oldest German posts, which a newest-N window would have dropped.
    history = [(f"palabra{i}", "Spanish") for i in range(600)]
    history += [("Fernweh", "German"), ("Weltschmerz", "German"), ("komorebi", "Japanese")]
    assert language_for_date(date(2026, 10, 12)) == "German"
    create = fake_api(monkeypatch, [payload("German", word="komorebi"), payload("German", word="Feierabend")])
    monkeypatch.setattr(main_reveal, "load_used_word_history", lambda *a, **kw: history)
    monkeypatch.setattr(main_reveal, "render_card_image", lambda **kw: (tmp_path / "card.png", "sunset"))
    monkeypatch.setattr(main_reveal, "post_with_image", Mock())
    settings = SimpleNamespace(timezone=ZoneInfo("America/New_York"), output_dir=tmp_path,
        database_url="", claude_api_key="key", claude_model="model", allow_curated_fallback=False,
        posting_enabled=False, dry_run=True, card_theme="sunset")
    main_reveal.run_main_reveal_job(settings, datetime(2026, 10, 12, 17, tzinfo=timezone.utc))

    first_prompt = create.call_args_list[0].kwargs["messages"][0]["content"]
    exclusions = first_prompt.split("Excluded words (already used): ")[1].splitlines()[0].split(", ")
    assert exclusions == ["Fernweh", "Weltschmerz"]
    # A cross-language repeat is still caught by the full-history check.
    assert create.call_count == 2
    log = json.loads((tmp_path / "2026-10-12/main_reveal/intended_post_main_reveal.json").read_text())
    assert log["word"] == "Feierabend"
