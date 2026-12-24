import fcntl
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from wordvoyage.jobs import main_reveal
from wordvoyage.storage.thread_state import PostRef, set_post_ref, synthetic_ref

NOW = datetime(2026, 10, 7, 1, tzinfo=timezone.utc)  # Still Oct 6 in New York.


@pytest.fixture
def harness(monkeypatch, tmp_path):
    settings = SimpleNamespace(output_dir=tmp_path, timezone=ZoneInfo('America/New_York'),
        dry_run=False, posting_enabled=True, allow_extra_daily_post=False,
        force_slot='main_reveal', database_url='mock', claude_api_key='test', claude_model='test',
        allow_curated_fallback=False, card_theme='sunset', bluesky_handle='test', bluesky_app_password='test')
    word = dict(word='sobremesa', language='Spanish', meaning='After-meal time at the table.',
        etymology='From sobre and mesa.', pronunciation='soh-breh-MEH-sah',
        usage_example_native='Seguimos de sobremesa.', usage_example_translation='We linger after lunch.',
        usage_example_english_with_word='We enjoyed sobremesa.', alt_text='Test card')
    generate = Mock(return_value=word)
    history = Mock(return_value=[])
    claim = Mock(return_value=True)
    publish = Mock(return_value={'uri': 'at://did:plc:test/app.bsky.feed.post/1', 'cid': 'real-cid'})
    render = Mock(return_value=(tmp_path / 'card.png', 'sunset'))
    for name, mock in [('generate_word_payload', generate), ('load_used_word_history', history),
                       ('claim_word_if_new', claim), ('post_with_image', publish), ('render_card_image', render)]:
        monkeypatch.setattr(main_reveal, name, mock)
    return SimpleNamespace(settings=settings, root=tmp_path / '2026-10-06', generate=generate,
                           history=history, claim=claim, publish=publish, render=render)


def published(h):
    set_post_ref(h.root, 'main_reveal', PostRef('at://did:plc:test/app.bsky.feed.post/old', 'old-cid'))
    directory = h.root / 'main_reveal'
    directory.mkdir()
    (directory / 'intended_post_main_reveal.json').write_text('{"word":"oldword"}')
    return {p: p.read_bytes() for p in h.root.rglob('*') if p.is_file()}


def assert_preserved(files):
    assert all(p.read_bytes() == content for p, content in files.items())


def test_existing_post_skips_even_with_force_slot(harness):
    h = harness
    files = published(h)
    main_reveal.run_main_reveal_job(h.settings, NOW)
    h.generate.assert_not_called()
    h.history.assert_not_called()
    h.publish.assert_not_called()
    assert_preserved(files)


def test_successful_first_run_blocks_second(harness):
    h = harness
    main_reveal.run_main_reveal_job(h.settings, NOW)
    main_reveal.run_main_reveal_job(h.settings, NOW)
    h.generate.assert_called_once()
    h.publish.assert_called_once()
    assert not (h.root / 'main_reveal_publish_pending.json').exists()


def test_dry_reference_does_not_block_live_post(harness):
    h = harness
    set_post_ref(h.root, 'main_reveal', synthetic_ref(date(2026, 10, 6), 'main_reveal', 'test'))
    main_reveal.run_main_reveal_job(h.settings, NOW)
    h.publish.assert_called_once()


@pytest.mark.parametrize('dry_run,enabled', [(True, True), (False, False)])
def test_preview_preserves_live_state_and_never_claims_word(harness, dry_run, enabled):
    h = harness
    files = published(h)
    h.settings.dry_run, h.settings.posting_enabled = dry_run, enabled
    main_reveal.run_main_reveal_job(h.settings, NOW)
    assert_preserved(files)
    h.claim.assert_not_called()
    h.publish.assert_not_called()
    assert len(list(h.root.glob('previews/*/thread_state.json'))) == 1


def test_explicit_extra_post_keeps_original_thread(harness):
    h = harness
    files = published(h)
    h.settings.allow_extra_daily_post = True
    main_reveal.run_main_reveal_job(h.settings, NOW)
    assert_preserved(files)
    h.publish.assert_called_once()
    assert len(list(h.root.glob('extra-posts/*/thread_state.json'))) == 1
    assert 'sobremesa' in main_reveal._load_used_words_from_artifacts(h.settings.output_dir)


def test_new_local_day_can_publish(harness):
    h = harness
    published(h)
    main_reveal.run_main_reveal_job(h.settings, NOW + timedelta(days=1))
    h.publish.assert_called_once()
    assert (h.settings.output_dir / '2026-10-07/thread_state.json').exists()


def test_uncertain_publish_blocks_retry_even_with_override(harness):
    h = harness
    h.publish.side_effect = TimeoutError('Outcome unknown')
    with pytest.raises(TimeoutError):
        main_reveal.run_main_reveal_job(h.settings, NOW)
    assert (h.root / 'main_reveal_publish_pending.json').exists()
    h.settings.allow_extra_daily_post = True
    with pytest.raises(RuntimeError, match='unconfirmed outcome'):
        main_reveal.run_main_reveal_job(h.settings, NOW)
    h.publish.assert_called_once()
    h.generate.assert_called_once()


@pytest.mark.parametrize('bad_state', ['{', '[]', '{"posts":[]}', '{"posts":{"main_reveal":{"uri":"missing cid"}}}'])
def test_unreadable_state_fails_closed(harness, bad_state):
    h = harness
    h.root.mkdir()
    (h.root / 'thread_state.json').write_text(bad_state)
    with pytest.raises(RuntimeError, match='Cannot safely read'):
        main_reveal.run_main_reveal_job(h.settings, NOW)
    h.generate.assert_not_called()
    h.publish.assert_not_called()


def test_simultaneous_local_run_skips(harness):
    h = harness
    h.root.mkdir()
    with (h.root / '.main_reveal.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main_reveal.run_main_reveal_job(h.settings, NOW)
    h.generate.assert_not_called()
    h.publish.assert_not_called()


def test_override_defaults_off_and_is_configurable(monkeypatch):
    from wordvoyage import config
    monkeypatch.setattr(config, 'load_dotenv', lambda **kwargs: None)
    monkeypatch.delenv('ALLOW_EXTRA_DAILY_POST', raising=False)
    assert config.load_settings().allow_extra_daily_post is False
    monkeypatch.setenv('ALLOW_EXTRA_DAILY_POST', 'true')
    assert config.load_settings().allow_extra_daily_post is True
