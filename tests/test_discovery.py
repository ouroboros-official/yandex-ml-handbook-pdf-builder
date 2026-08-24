from handbook_parser.discovery import build_manifest, normalize_url, output_filename


def test_normalize_url() -> None:
    assert (
        normalize_url("https://academy.yandex.ru/handbook/ml/article/about/?x=1#top")
        == "https://education.yandex.ru/handbook/ml/article/about"
    )


def test_output_filename() -> None:
    assert output_filename("8.6", "yazykovye-modeli") == "08.06_yazykovye-modeli.pdf"


def test_manifest_preserves_order_and_deduplicates() -> None:
    chapters = [
        {
            "Name": "2. Second",
            "Articles": [
                {"Slug": "b", "Title": "B", "numberInCourse": "2.1"},
                {"Slug": "duplicate", "Title": "D", "numberInCourse": "2.2"},
            ],
        },
        {
            "Name": "3. Third",
            "Articles": [
                {"Slug": "duplicate", "Title": "D2", "numberInCourse": "3.1"},
                {"Slug": "c", "Title": "C", "numberInCourse": "3.2"},
            ],
        },
    ]
    manifest = build_manifest(chapters)
    assert [item.slug for item in manifest.lessons] == ["b", "duplicate", "c"]
    assert [item.order for item in manifest.lessons] == [1, 2, 3]
