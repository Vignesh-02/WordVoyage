"""Stable language selection based on the scheduled local date."""

from datetime import date


LANGUAGE_ROTATION = (
    "Spanish",
    "Japanese",
    "Brazilian Portuguese",
    "French",
    "Korean",
    "Italian",
    "German",
    "English",
)

# Keep this anchor fixed: changing it changes every day's assigned language.
ROTATION_START = date(2026, 10, 6)


def language_for_date(target_date: date) -> str:
    """Retries, restarts, and separate jobs on the same date use one language."""
    return LANGUAGE_ROTATION[(target_date - ROTATION_START).days % len(LANGUAGE_ROTATION)]


def validate_language(data: dict, expected: str) -> str | None:
    """Validate the declared language, allowing only narrow label aliases."""
    actual = " ".join(str(data.get("language", "")).split()).casefold()
    accepted = {expected.casefold()}
    if expected == "Brazilian Portuguese":
        accepted.add("portuguese (brazil)")
    elif expected == "English":
        accepted.add("english with foreign origins")
    if actual not in accepted:
        return f"Language mismatch: expected {expected}, got {data.get('language')!r}."
    data["language"] = expected
    return None
