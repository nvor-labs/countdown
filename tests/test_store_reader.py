"""The store reader's client (store.reader.store): what it logs about where the store is."""

import logging

from countdown_shared.store import reader

# conftest's store fixture stands in for reader.store; this is the real one.
STORE = reader.store


def test_the_logged_url_has_no_credentials(monkeypatch, caplog):
    monkeypatch.setenv("REDIS_URL", "redis://someone:secret@redis.internal:6379/0")
    STORE.cache_clear()

    try:
        with caplog.at_level(logging.INFO, logger=reader.__name__):
            STORE()
    finally:
        STORE.cache_clear()

    assert "redis://redis.internal:6379/0" in caplog.text
    assert "secret" not in caplog.text
    assert "someone" not in caplog.text
