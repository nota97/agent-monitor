from providers.telegram_text import TELEGRAM_TEXT_LIMIT, split_telegram_text


def test_short_telegram_text_not_split():
    assert split_telegram_text("hello") == ["hello"]


def test_long_telegram_text_is_split_with_index():
    text = "a" * (TELEGRAM_TEXT_LIMIT + 10)
    chunks = split_telegram_text(text)
    assert len(chunks) == 2
    assert chunks[0].startswith("(1/2)")
    assert chunks[1].startswith("(2/2)")
    assert all(len(chunk) <= TELEGRAM_TEXT_LIMIT + 10 for chunk in chunks)


def test_telegram_text_prefers_line_breaks():
    text = ("第一行\n" * 1200).strip()
    chunks = split_telegram_text(text)
    assert len(chunks) > 1
    assert "第一行" in chunks[0]
