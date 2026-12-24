from __future__ import annotations

import json
import re
from datetime import date

from wordvoyage.generate.language_rotation import language_for_date, validate_language


# Upper bound on words listed in the prompt. The job passes only today's
# language, which is far below this; the cap just guards prompt size.
MAX_PROMPT_EXCLUSIONS = 500


class ClaudeAccountError(RuntimeError):
    """A Claude API error that retrying the same request cannot fix."""


# 400/401/403/404 mean the request or account is wrong (bad key, no credits,
# unknown model, invalid request). The identical retry would fail the same way.
_NON_RETRYABLE_ERRORS = (
    "BadRequestError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
)


def _non_retryable_error_types(anthropic_module) -> tuple[type, ...]:
    types = (getattr(anthropic_module, name, None) for name in _NON_RETRYABLE_ERRORS)
    return tuple(t for t in types if isinstance(t, type))


def _account_error_message(exc: Exception) -> str:
    status = getattr(exc, "status_code", "?")
    detail = getattr(exc, "message", None) or str(exc)
    request_id = getattr(exc, "request_id", None)
    hint = ""
    if "credit balance" in detail.lower():
        hint = (
            " Add credits in the Claude Console under Plans & Billing, "
            "then rerun the job."
        )
    elif status == 401:
        hint = " Check that CLAUDE_API_KEY is set to a valid, active key."
    elif status == 404:
        hint = " Check that CLAUDE_MODEL names a model your account can use."
    suffix = f" (request_id: {request_id})" if request_id else ""
    return f"Claude API rejected the request [{status}]: {detail}.{hint} Not retrying.{suffix}"


def _extract_json_object(text: str) -> str | None:
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start >= 0 and end > start:
        return stripped[start : end + 1]
    return None


def _validate_quality(data: dict) -> str | None:
    blocked_fragments = [
        "hiragana/kanji",
        "kanji + hiragana",
        "hiragana + kanji",
        "kanji and hiragana",
        "hiragana and kanji",
        "placeholder",
        "insert text",
        "lorem ipsum",
    ]
    blocked_chars = ["□", "�"]
    text_fields = [
        str(data.get("word", "")),
        str(data.get("script", "")),
        str(data.get("meaning", "")),
        str(data.get("etymology", "")),
        str(data.get("usage_example_native", "")),
        str(data.get("usage_example_translation", "")),
    ]
    combined = "\n".join(text_fields).casefold()
    for fragment in blocked_fragments:
        if fragment in combined:
            return f"Blocked placeholder fragment detected: {fragment}"
    for ch in blocked_chars:
        if ch in combined:
            return f"Blocked placeholder character detected: {ch}"
    return None


def _sanitize_placeholder_markers(data: dict) -> None:
    patterns = [
        r"kanji\s*(and|\+)\s*hiragana",
        r"hiragana\s*(and|\+)\s*kanji",
    ]

    def clean(value: str) -> str:
        output = value
        for pattern in patterns:
            output = re.sub(pattern, "", output, flags=re.IGNORECASE)
        return " ".join(output.split()).strip(" -–—,;:/")

    word = clean(str(data.get("word", "")))
    script = clean(str(data.get("script", "")))

    # If word becomes empty after cleanup, fall back to transliteration.
    translit = str(data.get("transliteration", "")).strip()
    if not word and translit:
        word = translit

    data["word"] = word
    data["script"] = script


def _validate_etymology_quality(data: dict) -> str | None:
    etymology = str(data.get("etymology", "")).strip()
    lower = etymology.casefold()
    if not etymology:
        return "Etymology is empty."

    # Reject hard speculative/hallucination-prone framing.
    hard_speculative = [
        "thought to come from",
        "believed to come from",
        "unclear origin",
        "unknown origin",
    ]
    for phrase in hard_speculative:
        if phrase in lower:
            return f"Etymology is too speculative ({phrase})."

    # Reject poetic filler in etymology sections.
    poetic_filler = [
        "poetic word",
        "cherished in literature",
        "evoking",
        "blending",
        "celestial",
        "soulful",
        "timeless beauty",
    ]
    for phrase in poetic_filler:
        if phrase in lower:
            return f"Etymology contains non-etymological filler ({phrase})."

    # Prefer linguistic anchors, but do not hard-fail if absent.
    # Claude sometimes returns concise valid etymology without explicit anchor words.
    anchors = [
        "from ",
        "derived from",
        "borrowed from",
        "ultimately from",
        "via ",
        "formed from",
        "compound of",
        "combines ",
        "combining ",
        "+",
    ]
    has_anchor = any(anchor in lower for anchor in anchors)
    if not has_anchor:
        # Without an anchor, soft speculative words are too weak.
        soft_speculative = [
            "possibly",
            "probably",
            "may come from",
            "might come from",
        ]
        for phrase in soft_speculative:
            if phrase in lower:
                return f"Etymology is too speculative ({phrase}) without linguistic anchor."

    # Keep it concise and factual.
    if len(etymology) > 220:
        return "Etymology is too long; likely verbose or speculative."

    return None


def _contains_ipa(text: str) -> bool:
    if "/" in text or "[" in text or "]" in text:
        return True
    # Common IPA Unicode blocks.
    for ch in text:
        cp = ord(ch)
        if 0x0250 <= cp <= 0x02AF:  # IPA Extensions
            return True
        if 0x1D00 <= cp <= 0x1D7F:  # Phonetic Extensions
            return True
        if 0x1D80 <= cp <= 0x1DBF:  # Phonetic Extensions Supplement
            return True
    return False


def _validate_pronunciation_quality(data: dict) -> str | None:
    pronunciation = str(data.get("pronunciation", "")).strip()
    if not pronunciation:
        return "Pronunciation is empty."
    if _contains_ipa(pronunciation):
        return "Pronunciation must be plain-English phonetic, not IPA."
    return None


def _ensure_english_usage_with_word(data: dict) -> None:
    if str(data.get("usage_example_english_with_word", "")).strip():
        return
    word = str(data.get("word", "")).strip()
    meaning = str(data.get("meaning", "")).strip().rstrip(".")
    if word:
        data["usage_example_english_with_word"] = f"I felt {word} today: {meaning}."
    else:
        data["usage_example_english_with_word"] = "I felt this word's meaning in real life today."


def _build_safe_alt_text(data: dict) -> str:
    word = str(data.get("word", "")).strip()
    language = str(data.get("language", "")).strip()
    script = str(data.get("script", "")).strip()
    meaning = str(data.get("meaning", "")).strip()
    native = str(data.get("usage_example_native", "")).strip()
    translation = str(data.get("usage_example_translation", "")).strip()
    usage = str(data.get("usage_example_english_with_word", "")).strip()
    script_part = f" ({script})" if script else ""
    text = (
        f"WordVoyage card for {word}{script_part} in {language}. "
        f"Meaning: {meaning} "
        f"Native example: {native} "
        f"English translation: {translation} "
        f"English usage: {usage}"
    )
    text = " ".join(text.split())
    return text[:497] + "..." if len(text) > 500 else text


def _claude_generate(
    api_key: str,
    model: str,
    target_date: date,
    excluded_words: list[str] | None = None,
    *,
    target_language: str,
    rejected_words: list[str] | None = None,
) -> tuple[dict | None, str]:
    if not api_key:
        return None, "CLAUDE_API_KEY is missing."
    if not model.strip():
        return None, "CLAUDE_MODEL is blank."
    try:
        import anthropic
    except Exception as exc:
        return None, f"anthropic import failed: {exc}"

    prompt = f"""
You are writing one "word of the day" for a social media account.
Return STRICT JSON only.

Date: {target_date.isoformat()}
Today's language: {target_language}.
Choose exactly one word used in {target_language}. Do not switch to another language.
Set the JSON language field to exactly "{target_language}".
On English days, choose an established English word with a documented foreign origin.
Choose a beautiful, culturally rich, or hard-to-translate word.
Use factual, concise etymology. Avoid speculation. If uncertain, choose a different word.
Pronunciation must be plain English phonetics (example: soh-breh-MEH-sah). Do NOT use IPA symbols, slashes, or brackets.
Do not pick a word from the excluded list.
Avoid close variants of excluded words and repetitive word families or themes.

JSON schema:
{{
  "word": "string",
  "language": "string",
  "script": "string (optional, empty if not applicable)",
  "transliteration": "string",
  "pronunciation": "string",
  "meaning": "1 sentence",
  "etymology": "1 concise sentence",
  "usage_example_native": "1 natural sentence in the original language",
  "usage_example_translation": "1 sentence in English translation",
  "usage_example_english_with_word": "1 English sentence that directly uses the word",
  "caption": "Bluesky-safe text under 300 chars",
  "alt_text": "image accessibility text under 500 chars"
}}
"""
    # Rejections are newest-first and must survive the bounded history window.
    prompt_exclusions: list[str] = []
    seen: set[str] = set()
    for word in [*(rejected_words or []), *(excluded_words or [])]:
        cleaned = " ".join(word.split())
        if cleaned and cleaned.casefold() not in seen:
            seen.add(cleaned.casefold())
            prompt_exclusions.append(cleaned)
    if prompt_exclusions:
        sample = ", ".join(prompt_exclusions[:MAX_PROMPT_EXCLUSIONS])
        prompt += f"\nExcluded words (already used): {sample}\n"
    if rejected_words:
        prompt += (
            "\nRetry feedback: your previous choices were rejected because they already exist "
            "in the word history.\n"
            f"Rejected choices in this run (newest first): {json.dumps(rejected_words, ensure_ascii=False)}\n"
            f"Choose a different, attested {target_language} word. Do not return these choices "
            "again or change their spelling to evade the check. Keep the same language.\n"
        )
    non_retryable = _non_retryable_error_types(anthropic)
    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
        )
        if response.stop_reason == "max_tokens":
            return None, "Claude response was truncated at the output token limit."
        raw = "".join(block.text for block in response.content if block.type == "text")
        if not raw.strip():
            return None, "Claude response contained no text blocks."
        json_text = _extract_json_object(raw)
        if not json_text:
            return None, "Claude response did not contain valid JSON object."
        data = json.loads(json_text)
        if not isinstance(data, dict):
            return None, "Claude JSON must be an object."
        language_error = validate_language(data, target_language)
        if language_error:
            return None, language_error
        # Backward compatibility if model returns old keys.
        if not data.get("usage_example_native") and data.get("usage_example"):
            data["usage_example_native"] = data["usage_example"]
        if not data.get("usage_example_translation") and data.get("usage_translation"):
            data["usage_example_translation"] = data["usage_translation"]
        _ensure_english_usage_with_word(data)

        required = [
            "word",
            "language",
            "transliteration",
            "pronunciation",
            "meaning",
            "etymology",
            "usage_example_native",
            "usage_example_translation",
            "usage_example_english_with_word",
            "caption",
        ]
        if any(not str(data.get(k, "")).strip() for k in required):
            return None, "Claude JSON missing required fields."
        data.setdefault("script", "")
        _sanitize_placeholder_markers(data)
        if not str(data.get("word", "")).strip():
            return None, "Word became empty after sanitization."
        quality_error = _validate_quality(data)
        if quality_error:
            return None, quality_error
        ety_error = _validate_etymology_quality(data)
        if ety_error:
            return None, ety_error
        pron_error = _validate_pronunciation_quality(data)
        if pron_error:
            return None, pron_error
        # Always use deterministic alt text based on actual payload fields.
        data["alt_text"] = _build_safe_alt_text(data)
        data["source"] = f"claude:{model}"
        return data, ""
    except Exception as exc:
        if non_retryable and isinstance(exc, non_retryable):
            raise ClaudeAccountError(_account_error_message(exc)) from exc
        return None, f"Claude request failed: {exc}"


def generate_word_payload(
    target_date: date,
    api_key: str,
    model: str,
    *,
    allow_fallback: bool,
    max_attempts: int = 3,
    excluded_words: list[str] | None = None,
    rejected_words: list[str] | None = None,
) -> dict:
    """
    Generate one daily payload.
    Claude-only generation (no curated fallback).
    """
    _ = allow_fallback  # Reserved for backwards compatibility; fallback is intentionally disabled.
    target_language = language_for_date(target_date)
    errors: list[str] = []
    for _ in range(max(1, max_attempts)):
        claude_payload, err = _claude_generate(
            api_key=api_key,
            model=model,
            target_date=target_date,
            excluded_words=excluded_words,
            target_language=target_language,
            rejected_words=rejected_words,
        )
        if claude_payload:
            return claude_payload
        errors.append(err)

    raise RuntimeError(f"Claude generation failed. Errors: {' | '.join(errors)}")
