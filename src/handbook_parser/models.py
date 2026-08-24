"""Manifest data models."""

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class Lesson:
    """One ordered Handbook lesson and its local export state."""

    source_url: str
    canonical_url: str
    slug: str
    title: str
    chapter_number: int
    chapter_title: str
    lesson_number: str
    order: int
    output_filename: str
    status: str = "pending"
    attempts: int = 0
    last_error: str | None = None
    exported_at: str | None = None
    pdf_size: int | None = None
    page_count: int | None = None
    source_text_length: int | None = None
    source_tail: str | None = None
    warnings: list[str] = field(default_factory=list)
    media_audit: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Lesson":
        """Build a lesson while tolerating future manifest fields."""
        known = cls.__dataclass_fields__
        return cls(**{key: item for key, item in value.items() if key in known})

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return asdict(self)


@dataclass(slots=True)
class Manifest:
    """Ordered Handbook manifest."""

    source: str
    generated_at: str
    discovery_method: str
    lessons: list[Lesson]
    schema_version: int = 1

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Manifest":
        return cls(
            source=value["source"],
            generated_at=value["generated_at"],
            discovery_method=value.get("discovery_method", "unknown"),
            lessons=[Lesson.from_dict(item) for item in value.get("lessons", [])],
            schema_version=value.get("schema_version", 1),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source": self.source,
            "generated_at": self.generated_at,
            "discovery_method": self.discovery_method,
            "chapter_count": len({item.chapter_number for item in self.lessons}),
            "lesson_count": len(self.lessons),
            "lessons": [item.to_dict() for item in self.lessons],
        }
