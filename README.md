# Yandex ML Handbook PDF builder

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)

Локальный воспроизводимый CLI-сборщик публичного [Yandex ML Handbook](https://education.yandex.ru/handbook/ml) в отдельные чистые PDF и одну книгу с закладками.

Инструмент не обходит авторизацию или защитные механизмы. Discovery читает публичный Next.js hydration payload одной статьи; экспорт выполняется последовательно в Chromium с небольшой паузой между страницами.

Полный каталог не берётся из sidebar: в DOM sidebar находится только текущая глава. CLI декодирует публичный `self.__next_f` React Flight payload, где уже присутствуют упорядоченные `chapters`, `Articles`, `Slug`, `Title` и `numberInCourse`. Результаты исследования текущей версии SPA сохранены в `data/discovery_report.json`.

## Требования

- Windows, macOS или Linux;
- Python 3.11+;
- [`uv`](https://docs.astral.sh/uv/);
- доступ к `education.yandex.ru` и `yastatic.net`.

Poppler не требуется: PDF проверяются и рендерятся в PNG через PyMuPDF.

## Установка

Как готовый Python-пакет напрямую из GitHub:

```bash
pip install "git+https://github.com/ouroboros-official/yandex-ml-handbook-pdf-builder.git"
playwright install chromium
handbook --help
```

Короткая установка по имени с PyPI пока недоступна: пакет туда не публиковался.

Для разработки из клонированного репозитория:

```bash
uv sync
uv run playwright install chromium
```

Если системный каталог кеша `uv` недоступен, укажите проектный кеш. Для PowerShell:

```powershell
$env:UV_CACHE_DIR = Join-Path (Get-Location) ".uv-cache"
uv sync --no-managed-python
uv run playwright install chromium
```

## Быстрый запуск

```bash
uv run handbook discover
uv run handbook export-one --url yazykovye-modeli --headed
uv run handbook export-all --resume
uv run handbook retry-failed
uv run handbook merge
uv run handbook validate
```

Глобальный `--log-level` ставится перед командой:

```bash
uv run handbook --log-level DEBUG export-one --url transformery --headed
```

## Команды

- `discover` — извлечь полный порядок глав и уроков в `data/manifest.json`.
- `export-one --url URL_OR_SLUG` — экспортировать одну статью из manifest.
- `export-all --resume [--limit N]` — последовательно экспортировать все статьи. Валидные готовые PDF всегда пропускаются; `--force` перезаписывает их.
- `retry-failed [--limit N]` — повторить только элементы со статусом `failed`.
- `merge [--allow-incomplete]` — собрать книгу с двухуровневыми bookmarks. По умолчанию неполная сборка запрещена.
- `validate [--no-render]` — проверить отдельные PDF и книгу, сохранить JSON-отчёт и PNG-превью начала, середины и конца.

Общие параметры экспорта: `--manifest`, `--failures`, `--output`, `--artifacts`, `--headed`, `--force`, `--retries`, `--delay`, `--media screen|print`.

## Результаты

```text
data/
  manifest.json
  failures.json
output/
  chapters/
    08.06_yazykovye-modeli.pdf
  yandex_ml_handbook.pdf
artifacts/
  failures/          # screenshot + HTML для неудачных попыток
  previews/          # PNG для визуальной проверки
  validation_report.json
```

Manifest обновляется атомарно после каждой попытки. Он хранит число попыток, точную ошибку, размер и число страниц, source tail и предупреждения. PDF сначала пишется во временный файл, структурно и текстово проверяется и только после этого атомарно заменяет целевой файл.

Перед печатью учебные `<details>` раскрываются, чтобы решения «под катом» не терялись. Canvas заменяется статическим PNG. Непечатаемые audio/video заменяются ссылкой (для video также сохраняется poster).

## Отладка и аккуратная нагрузка

По умолчанию используется headless Chromium, три ограниченные попытки с backoff и последовательный экспорт с задержкой в одну секунду. Для визуальной диагностики используйте `--headed`; для короткого прогона — `--limit`. Не уменьшайте задержку и не запускайте несколько полных сборок параллельно без необходимости.

При изменении структуры сайта сначала снова выполните `discover`. Если `#wysiwyg-client-content` или hydration schema изменились, CLI завершится явной ошибкой и сохранит диагностические artifacts вместо пустого PDF.

## Проверки разработки

```bash
uv run pytest
uv run ruff check .
uv run handbook --help
```

## Известные ограничения

- Живые интерактивные элементы печатаются в их текущем статическом состоянии; canvas предварительно заменяется PNG, iframe отмечаются предупреждением.
- Внешний вид зависит от публичных CSS и ресурсов Yandex на момент запуска.
- Шесть legacy-изображений граней кубика в уроке 16.4 сейчас возвращают HTTP 403 самим источником. Для них используется узкий семантический fallback `⚀`–`⚅`, зафиксированный в warnings manifest; другие битые изображения остаются ошибкой.
- Автоматическая проверка находит структурные, текстовые и многие полнотные дефекты, но PNG-превью всё равно следует визуально просмотреть после заметного изменения сайта или print CSS.

## Лицензия и attribution

Исходный код распространяется на условиях [GNU Affero General Public License v3.0 only](LICENSE) (`AGPL-3.0-only`). Полный текст и отказ от гарантий находятся в `LICENSE`.

Если вы используете, изменяете или распространяете проект, пожалуйста, там, где это практически разумно, сохраните [NOTICE](NOTICE) и укажите «Yandex ML Handbook PDF Builder — Copyright (C) 2026 Ilya Rodin (@ouroboros-official)» со ссылкой на [исходный репозиторий](https://github.com/ouroboros-official/yandex-ml-handbook-pdf-builder). Это просьба об attribution для сохранения provenance, а не дополнительное условие или ограничение поверх AGPL-3.0-only.

Тексты уроков, изображения, формулы, стили сайта, названия и товарные знаки Yandex принадлежат их правообладателям и не перелицензируются этим проектом. Репозиторий публикует код экспортера и публичные метаданные курса, но не сгенерированные PDF или скачанное содержимое уроков. Проект независимый и не аффилирован с Yandex. Подробнее — в [NOTICE](NOTICE).
