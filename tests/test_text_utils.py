import numpy as np

from app.tts import SentenceSplitter, clean_for_speech
from app.vad import FRAME, SileroVAD, UtteranceSegmenter


def test_sentence_splitter_streaming():
    s = SentenceSplitter()
    out = []
    for d in ["Sure! We have basm", "ati rice. It costs 2450 rupees. Would", " you like some?"]:
        out += s.feed(d)
    out += s.flush()
    assert out == ["Sure! We have basmati rice.", "It costs 2450 rupees.", "Would you like some?"]


def test_clean_for_speech():
    assert clean_for_speech("**Total:** Rs. 1,200 😊") == "Total: rupees 1200"


def test_vad_silence_is_not_speech():
    vad = SileroVAD()
    seg = UtteranceSegmenter(vad)
    for _ in range(50):
        assert seg.feed(np.zeros(FRAME, dtype=np.float32)) is None
    assert not seg.in_speech


def test_number_words():
    from app.speech_text import digits_words, money_words, number_to_words

    assert number_to_words(2450) == "two thousand four hundred fifty"
    assert number_to_words(1200) == "one thousand two hundred"
    assert number_to_words(5590) == "five thousand five hundred ninety"
    assert number_to_words(0) == "zero"
    assert number_to_words(1_250_000) == "one million two hundred fifty thousand"
    assert money_words(165) == "one hundred sixty-five rupees"
    assert money_words(104999) == "one lakh five thousand rupees"
    assert money_words(429999) == "four lakh thirty thousand rupees"
    assert money_words(619998) == "six lakh twenty thousand rupees"
    assert money_words(49999) == "fifty thousand rupees"
    assert money_words(125500) == "about one lakh twenty-six thousand rupees"
    assert money_words(429999, exact=True) == "four lakh twenty-nine thousand nine hundred ninety-nine rupees"
    assert money_words(12_500_000) == "one crore twenty-five lakh rupees"
    assert digits_words("03001234567") == "zero three zero zero, one two three four, five six seven"


def test_waits_for_long_pause_and_trims_it():
    seg = UtteranceSegmenter(SileroVAD(), end_silence_ms=2500)
    # Fake a VAD: speech, a 1.5 s pause, more speech, then silence.
    pattern = [True] * 30 + [False] * 47 + [True] * 30 + [False] * 100
    seg.vad.is_speech = lambda frame, it=iter(pattern): next(it)
    events = [seg.feed(np.zeros(FRAME, dtype=np.float32)) for _ in pattern]
    ends = [e for e in events if e is not None and e.kind == "end"]
    assert len(ends) == 1  # the 1.5 s pause did not split the answer
    end_at = next(i for i, e in enumerate(events) if e is not None and e.kind == "end")
    assert end_at - 106 >= int(2500 / 32)  # waited ~2.5 s after the last speech
    assert ends[0].audio.size / 16000 < 30 * 0.032 * 2 + 1.5 + 0.4 + 0.4  # trailing silence trimmed
