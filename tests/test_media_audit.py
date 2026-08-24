from handbook_parser.cli import _media_audit_valid


def test_media_audit_requires_clean_source_and_print_state() -> None:
    clean = {
        "broken": [],
        "print": {"broken": [], "remainingCanvas": 0, "remainingIframe": 0},
    }
    assert _media_audit_valid(clean)

    assert not _media_audit_valid(None)
    assert not _media_audit_valid({"broken": []})
    assert not _media_audit_valid({**clean, "broken": [{"src": "broken.png"}]})
    assert not _media_audit_valid(
        {**clean, "print": {"broken": [], "remainingCanvas": 1, "remainingIframe": 0}}
    )
