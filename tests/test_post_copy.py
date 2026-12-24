from wordvoyage.content.post_copy import MAX_BSKY_TEXT, build_main_caption


def payload(meaning, word="Besinnlichkeit", language="German", pronunciation="buh-ZIN-likh-kyte"):
    return {"word": word, "language": language, "pronunciation": pronunciation, "meaning": meaning}


def meaning_line(caption):
    return next(line for line in caption.splitlines() if line.startswith("Meaning: "))[len("Meaning: "):]


def test_meaning_that_fits_is_kept_whole():
    # The real Dec 23 meaning that used to be cut at "associated with th".
    meaning = ("A quiet, reflective calm in which one slows down and contemplates, "
               "especially associated with the Advent and Christmas season.")
    caption = build_main_caption(payload(meaning))
    assert meaning_line(caption) == meaning
    assert len(caption) <= MAX_BSKY_TEXT
    assert caption.endswith("#LangSky #LearnGerman #WordVoyage")


def test_long_meaning_falls_back_to_first_sentence():
    first = "Fine, scattered snowflakes that drift on the wind under a clear sky."
    meaning = first + " " + "It is often blown over from distant snowy mountains far away. " * 4
    assert meaning_line(build_main_caption(payload(meaning))) == first


def test_overlong_sentence_is_cut_at_a_word_boundary():
    words = [f"word{i}" for i in range(80)]
    meaning = " ".join(words) + "."
    caption = build_main_caption(payload(meaning))
    line = meaning_line(caption)
    assert line.endswith("…")
    assert line[:-1].split(" ")[-1] in words  # last kept token is a whole word
    assert len(caption) <= MAX_BSKY_TEXT
    assert "Tell us how you use it." in caption
    assert caption.endswith("#LangSky #LearnGerman #WordVoyage")


def test_abbreviation_does_not_end_first_sentence_early():
    meaning = "A feeling of calm, e.g. on a quiet winter evening at home."
    assert meaning_line(build_main_caption(payload(meaning))) == meaning


def test_no_pronunciation_and_empty_meaning():
    caption = build_main_caption(payload("", pronunciation=""))
    assert caption.startswith("Today's word is 'Besinnlichkeit' (German).")
    assert len(caption) <= MAX_BSKY_TEXT
