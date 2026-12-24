from __future__ import annotations

import re


BASE_TAGS = ["#LangSky", "#WordVoyage"]
MAX_BSKY_TEXT = 295

LANGUAGE_TAGS = {
    "spanish": "#LearnSpanish",
    "korean": "#LearnKorean",
    "german": "#LearnGerman",
    "brazilian portuguese": "#LearnPortuguese",
    "portuguese": "#LearnPortuguese",
    "japanese": "#LearnJapanese",
    "french": "#LearnFrench",
    "italian": "#LearnItalian",
    "english": "#LearnEnglish",
}


def _language_tag(language: str) -> str:
    return LANGUAGE_TAGS.get(language.strip().casefold(), f"#Learn{language.replace(' ', '')}")


def hashtags_for(language: str) -> str:
    tags = [BASE_TAGS[0], _language_tag(language), BASE_TAGS[1]]
    return " ".join(dict.fromkeys(tags))


def main_hashtags_for(language: str) -> str:
    return hashtags_for(language)


def _fit_caption(body: str, tags: str, max_len: int = MAX_BSKY_TEXT) -> str:
    """
    Keep caption safely below Bluesky post length limits.
    We reserve space for hashtag block and trim body if needed.
    """
    suffix = f"\n\n{tags}"
    if len(suffix) >= max_len:
        return suffix[:max_len]
    body_limit = max_len - len(suffix)
    trimmed = body.strip()
    if len(trimmed) > body_limit:
        trimmed = trimmed[: max(1, body_limit - 3)].rstrip() + "..."
    return f"{trimmed}{suffix}"


def _clip(text: str, max_len: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 3)].rstrip() + "..."


def _fit_meaning(text: str, max_len: int) -> str:
    """Fit the meaning into max_len characters without cutting a word in half.

    Order of preference: the full meaning, its first sentence, then the
    longest run of whole words followed by an ellipsis.
    """
    cleaned = " ".join(str(text).split()).strip()
    if len(cleaned) <= max_len:
        return cleaned
    first_sentence = re.split(r"(?<=[.!?])\s+", cleaned, maxsplit=1)[0]
    if len(first_sentence) <= max_len:
        return first_sentence
    cut = cleaned[: max(1, max_len - 1)]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "…"


def build_main_caption(payload: dict) -> str:
    word = payload["word"]
    language = payload["language"]
    pronunciation = str(payload.get("pronunciation", "")).strip()
    tags = main_hashtags_for(language)

    language_origin = language
    if pronunciation:
        language_origin = f"{language} · {pronunciation}"

    def body_with(meaning: str) -> str:
        return (
            f"Today's word is '{word}' ({language_origin}).\n"
            f"Meaning: {meaning}\n\n"
            "Have you seen this word before?\n"
            "Tell us how you use it."
        )

    # Give the meaning whatever room the rest of the caption leaves.
    fixed_len = len(body_with("")) + len(f"\n\n{tags}")
    meaning = _fit_meaning(payload.get("meaning", ""), max(1, MAX_BSKY_TEXT - fixed_len))
    return _fit_caption(body_with(meaning), tags)


def build_deep_dive_caption(payload: dict) -> str:
    word = payload["word"]
    language = payload["language"]
    native = _clip(payload["usage_example_native"], 85)
    english = _clip(payload["usage_example_translation"], 85)
    english_usage = _clip(payload.get("usage_example_english_with_word") or f"I felt {word} today.", 95)
    body = (
        f"You know that feeling? In {language}, it’s {word}.\n\n"
        f"Native ({language}): {native}\n"
        f"English: {english}\n\n"
        f"English usage: {english_usage}\n"
        "How would you use it today?"
    )
    return _fit_caption(body, hashtags_for(language))


def build_quiz_caption(payload: dict, has_deep_dive: bool) -> str:
    word = payload["word"]
    language = payload["language"]
    english_usage = payload.get("usage_example_english_with_word") or f"I felt {word} today."
    intro = (
        f"Quick challenge on {word}."
        if has_deep_dive
        else f"New word challenge: {word}."
    )
    body = (
        f"{intro}\n\n"
        f"Example in English: {english_usage}\n\n"
        f"Reply with 1 sentence in {language} + 1 in English.\n"
        "Best one gets a shoutout next post."
    )
    return _fit_caption(body, hashtags_for(language))
