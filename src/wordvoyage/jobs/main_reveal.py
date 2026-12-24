from __future__ import annotations

import json
import fcntl
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from wordvoyage.content.post_copy import build_main_caption
from wordvoyage.config import Settings
from wordvoyage.generate.claude_writer import generate_word_payload
from wordvoyage.generate.language_rotation import language_for_date, matches_rotation_language
from wordvoyage.publish.bluesky_client import post_with_image
from wordvoyage.render.card_renderer import render_card_image
from wordvoyage.storage.repositories import claim_word_if_new, load_used_word_history
from wordvoyage.storage.thread_state import PostRef, is_synthetic_ref, set_post_ref, set_slot_context, synthetic_ref


def _norm_word(value: str) -> str:
    return " ".join(str(value).split()).strip().casefold()


def _load_used_history_from_artifacts(output_dir: Path) -> list[tuple[str, str]]:
    """
    Best-effort (word, language) history from local artifacts, newest first, so
    uniqueness remains strong even if DB branch was reset or changed.
    """
    used: list[tuple[str, str]] = []
    pattern = output_dir.glob("**/main_reveal/intended_post_main_reveal.json")
    for path in sorted(pattern, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            word = str(data.get("word", "")).strip()
            if word:
                used.append((word, str(data.get("language", "")).strip()))
        except Exception:
            continue
    return used


def _load_used_words_from_artifacts(output_dir: Path) -> list[str]:
    return [word for word, _ in _load_used_history_from_artifacts(output_dir)]


def run_main_reveal_job(settings: Settings, now_utc: datetime) -> None:
    """Guard local daily publishing before generation or changing thread state."""
    day_root = settings.output_dir / now_utc.astimezone(settings.timezone).date().isoformat()
    day_root.mkdir(parents=True, exist_ok=True)
    # Held throughout generation/publishing so simultaneous local runs cannot race.
    with (day_root / ".main_reveal.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("A main-reveal run is already in progress for this date. Skipping.")
            return
        try:
            _run_guarded_main_reveal(settings, now_utc, day_root)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _run_guarded_main_reveal(settings: Settings, now_utc: datetime, day_root: Path) -> None:
    live = settings.posting_enabled and not settings.dry_run
    pending = day_root / "main_reveal_publish_pending.json"
    if live and pending.exists():
        raise RuntimeError(
            f"An earlier publish has an unconfirmed outcome. Check Bluesky and {pending} "
            "before retrying; the extra-post override does not bypass this check."
        )
    # Unlike the general thread reader, fail closed if existing state is unreadable.
    state_path = day_root / "thread_state.json"
    published = False
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            posts = state.get("posts", {})
            if not isinstance(posts, dict):
                raise ValueError("Invalid posts mapping")
            ref = posts.get("main_reveal")
            if ref is not None:
                if not isinstance(ref, dict) or not all(isinstance(ref.get(k), str) and ref[k] for k in ("uri", "cid")):
                    raise ValueError("Invalid main-reveal reference")
                published = not is_synthetic_ref(PostRef(uri=ref["uri"], cid=ref["cid"]))
        except (ValueError, AttributeError, OSError) as exc:
            raise RuntimeError(f"Cannot safely read today's publishing state: {state_path}") from exc
    run_root = day_root
    if published:
        if live and not getattr(settings, "allow_extra_daily_post", False):
            print(f"Main post already published for {day_root.name}. Skipping; FORCE_SLOT does not override this guard.")
            return
        # Keep the original day's thread, card and context intact for follow-ups.
        category = "extra-posts" if live else "previews"
        run_root = day_root / category / uuid4().hex
        print(f"{'Explicit extra post' if live else 'Preview'}: saving separately in {run_root}")
    elif not live and pending.exists():
        run_root = day_root / "previews" / uuid4().hex
    _run_main_reveal_job(settings, now_utc, run_root, pending)


def _run_main_reveal_job(settings: Settings, now_utc: datetime, day_root: Path, pending: Path) -> None:
    """Main daily word generation + image + post flow."""
    local_now = now_utc.astimezone(settings.timezone)
    target_date = local_now.date()
    target_language = language_for_date(target_date)
    print(f"Scheduled language for {target_date}: {target_language}")
    run_dir = day_root / "main_reveal"
    run_dir.mkdir(parents=True, exist_ok=True)

    history = [
        *load_used_word_history(settings.database_url, limit=5000),
        *_load_used_history_from_artifacts(settings.output_dir),
    ]
    # Every past word, any language: the hard duplicate check below.
    used_words = list(dict.fromkeys(word for word, _ in history))
    used_words_norm = {_norm_word(w) for w in used_words if _norm_word(w)}
    # Only today's language goes into the prompt, so the list stays short and
    # complete instead of dropping the oldest (and most famous) words.
    prompt_words = list(dict.fromkeys(
        word for word, language in history if matches_rotation_language(language, target_language)
    ))
    print(f"Excluding {len(prompt_words)} past {target_language} words in the prompt "
          f"({len(used_words)} words in full history).")
    payload = None
    claim_done = False
    max_claim_attempts = 20
    rejected_words: list[str] = []

    def record_duplicate(candidate: dict, reason: str, attempt: int) -> None:
        word = candidate["word"]
        normalized = _norm_word(word)
        # Move repeated rejections to the front without consuming extra slots.
        rejected_words[:] = [word, *(w for w in rejected_words if _norm_word(w) != normalized)]
        if normalized not in used_words_norm:
            used_words.append(word)
            used_words_norm.add(normalized)
        entry = {
            "rejected_at_utc": datetime.now(timezone.utc).isoformat(),
            "run_started_at_utc": now_utc.isoformat(),
            "target_date": target_date.isoformat(),
            "attempt": attempt,
            "word": word,
            "language": candidate["language"],
            "target_language": target_language,
            "model": settings.claude_model,
            "reason": reason,
        }
        with (run_dir / "duplicate_rejections.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")
        print(
            f"Duplicate word {word!r} ({candidate['language']}) rejected: {reason}; "
            f"attempt {attempt}/{max_claim_attempts}."
        )

    for attempt in range(1, max_claim_attempts + 1):
        candidate = generate_word_payload(
            target_date=target_date,
            api_key=settings.claude_api_key,
            model=settings.claude_model,
            allow_fallback=settings.allow_curated_fallback,
            excluded_words=prompt_words,
            rejected_words=rejected_words,
        )
        candidate_norm = _norm_word(candidate.get("word", ""))
        if candidate_norm and candidate_norm in used_words_norm:
            record_duplicate(candidate, "history_duplicate", attempt)
            continue
        # In live-post mode with DB configured, claim uniqueness before proceeding.
        if settings.posting_enabled and not settings.dry_run and settings.database_url:
            inserted = claim_word_if_new(settings.database_url, candidate)
            if not inserted:
                record_duplicate(candidate, "database_duplicate", attempt)
                continue
            claim_done = True
        payload = candidate
        break

    if payload is None:
        raise RuntimeError("Failed to produce a new unique word after multiple attempts.")
    set_slot_context(
        day_root=day_root,
        slot="main_reveal",
        context={
            "word": payload["word"],
            "language": payload["language"],
            "script": payload.get("script", ""),
            "transliteration": payload.get("transliteration", ""),
            "meaning": payload["meaning"],
            "etymology": payload["etymology"],
            "pronunciation": payload["pronunciation"],
            "usage_example_native": payload["usage_example_native"],
            "usage_example_translation": payload["usage_example_translation"],
            "usage_example_english_with_word": payload["usage_example_english_with_word"],
            "source": payload.get("source", "unknown"),
            "fallback_reason": payload.get("fallback_reason"),
        },
    )
    image_path, theme_name = render_card_image(
        payload=payload,
        output_dir=run_dir,
        target_date=target_date,
        theme_override=settings.card_theme,
    )
    caption = build_main_caption(payload)

    intended_post = {
        "mode": "dry_run" if settings.dry_run or not settings.posting_enabled else "live_post",
        "slot": "main_reveal",
        "target_date": target_date.isoformat(),
        "target_language": target_language,
        "generated_at_utc": now_utc.isoformat(),
        "source": payload.get("source", "unknown"),
        "fallback_reason": payload.get("fallback_reason"),
        "theme": theme_name,
        "word": payload["word"],
        "language": payload["language"],
        "usage_example_native": payload["usage_example_native"],
        "usage_example_translation": payload["usage_example_translation"],
        "usage_example_english_with_word": payload["usage_example_english_with_word"],
        "caption": caption,
        "alt_text": payload["alt_text"],
        "image_path": str(image_path),
        "reply_to_uri": None,
        "reply_to_cid": None,
    }

    log_file = run_dir / "intended_post_main_reveal.json"
    log_file.write_text(json.dumps(intended_post, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Generated word: {payload['word']} ({payload['language']})")
    print(f"Source: {payload.get('source', 'unknown')}")
    if payload.get("fallback_reason"):
        print(f"Fallback reason: {payload['fallback_reason']}")
    print(f"Theme: {theme_name}")
    print(f"Card image: {image_path}")
    print(f"Intended post log: {log_file}")

    if settings.dry_run or not settings.posting_enabled:
        ref = synthetic_ref(post_date=target_date, slot="main_reveal", word=payload["word"])
        set_post_ref(day_root=day_root, slot="main_reveal", ref=ref)
        print(f"Thread root saved (dry-run): uri={ref.uri}")
        print("Dry-run mode active. Skipping Bluesky publish.")
        return

    # A timeout/crash may happen after Bluesky accepts the post. Persist intent
    # before sending and require reconciliation rather than blindly posting again.
    with pending.open("x", encoding="utf-8") as marker:
        marker.write(json.dumps({"run_dir": str(run_dir), "word": payload["word"],
                                 "started_at_utc": datetime.now(timezone.utc).isoformat()}, indent=2))
    post_result = post_with_image(
        handle=settings.bluesky_handle,
        app_password=settings.bluesky_app_password,
        caption=caption,
        alt_text=payload["alt_text"],
        image_path=str(image_path),
    )
    set_post_ref(
        day_root=day_root,
        slot="main_reveal",
        ref=PostRef(uri=post_result["uri"], cid=post_result["cid"]),
    )
    pending.unlink()
    if not claim_done and settings.database_url:
        # Safety net when posting_enabled True but claim step wasn't executed for some reason.
        _ = claim_word_if_new(settings.database_url, payload)
    print(f"Published successfully: {post_result}")
