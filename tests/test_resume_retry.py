from handbook_parser.exporter import backoff_seconds
from handbook_parser.models import Lesson


def test_retry_state_fields_round_trip() -> None:
    item = Lesson(
        source_url="https://example.test/a",
        canonical_url="https://example.test/a",
        slug="a",
        title="A",
        chapter_number=1,
        chapter_title="One",
        lesson_number="1.1",
        order=1,
        output_filename="01.01_a.pdf",
        status="failed",
        attempts=3,
        last_error="timeout",
    )
    restored = Lesson.from_dict(item.to_dict())
    assert restored.status == "failed"
    assert restored.attempts == 3
    assert restored.last_error == "timeout"


def test_backoff_is_bounded() -> None:
    assert 1.5 <= backoff_seconds(1) < 2
    assert backoff_seconds(100) < 21
