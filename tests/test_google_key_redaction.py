"""Google's newer keys start with "AQ." instead of "AIza": they are hidden like the old ones."""
from axon import storage, untrusted
from axon.features import memory_files
from axon.session import activity

KEY = "AQ." + "Ab8" + "x_-9" * 12


def test_the_newer_google_key_is_recognised_everywhere():
    assert storage.SECRET_FORMATS.search(f"my key {KEY} here")
    assert any(label == "Google API key" and pattern.search(KEY) for pattern, label in memory_files._SECRET_LABELS)
    assert untrusted._SECRET_IN_URL.search(f"https://example.com/?k={KEY}")
    assert any(pattern.search(KEY) for pattern, _ in activity._PATTERNS)
    assert not storage.SECRET_FORMATS.search("see FAQ.md and AQ.short")
