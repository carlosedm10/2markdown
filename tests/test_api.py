"""Library API: `twomarkdown.convert`, run against the real batch engine."""

import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import fitz
import pytest

import twomarkdown
from twomarkdown import BatchResult, ConversionError, convert
from twomarkdown.api import _detached_markdown
from twomarkdown.batch import processor
from twomarkdown.config import (
    conversion_config,
    figure_config,
    llm_config,
    pdf_ocr_config,
)


def _settings() -> list[dict]:
    configs = (conversion_config, figure_config, llm_config, pdf_ocr_config)
    return [config.model_dump() for config in configs]


@pytest.fixture(autouse=True)
def _no_local_ocr_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's `.ocr-mode` must not send these tests to a vision model."""
    monkeypatch.setattr(conversion_config, "ocr_backend", "tesseract")
    monkeypatch.setattr(llm_config, "llm_enabled", False)


@pytest.fixture
def note(tmp_path: Path) -> Path:
    source = tmp_path / "note.txt"
    source.write_text("Hello library")
    return source


class TestSingleFile:
    def test_returns_body_and_writes_nothing(self, note: Path) -> None:
        text = convert(note)

        assert text.strip() == "Hello library"
        assert list(note.parent.iterdir()) == [note]

    def test_bytes_with_suffix_or_filename(self) -> None:
        assert "from bytes" in convert(b"from bytes", suffix="txt")
        assert "from bytes" in convert(b"from bytes", filename="some/dir/a.txt")

    def test_bytes_without_a_type_are_rejected(self) -> None:
        with pytest.raises(ValueError, match="suffix"):
            convert(b"hello")

    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            convert(tmp_path / "nope.txt")

    def test_output_returns_the_written_file(self, note: Path) -> None:
        out = note.parent / "out"

        text = convert(note, output=out)

        assert text == (out / "note.md").read_text()
        assert text.startswith("---\n")

    def test_reconverts_unless_asked_to_skip(self, note: Path) -> None:
        out = note.parent / "out"
        convert(note, output=out)
        (out / "note.md").write_text("edited by hand")

        assert convert(note, output=out, skip_existing=True) == "edited by hand"
        assert "Hello library" in convert(note, output=out)

    def test_skip_needs_the_same_content(self, note: Path) -> None:
        out = note.parent / "out"
        convert(note, output=out)
        note.write_text("Second draft")

        assert "Second draft" in convert(note, output=out, skip_existing=True)


    def test_output_never_overwrites_the_source(self, tmp_path: Path) -> None:
        source = tmp_path / "notes.md"
        source.write_text("# mine")

        with pytest.raises(ValueError, match="overwrite"):
            convert(source, output=tmp_path)

        assert source.read_text() == "# mine"

    def test_skip_never_returns_another_sources_output(self, tmp_path: Path) -> None:
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "note.txt").write_text(f"content of {name}")
        out = tmp_path / "out"
        convert(tmp_path / "a" / "note.txt", output=out)
        convert(tmp_path / "b" / "note.txt", output=out)

        again = convert(tmp_path / "a" / "note.txt", output=out, skip_existing=True)

        assert "content of a" in again


class TestFailureIsNeverStale:
    def test_failed_conversion_raises_despite_an_old_output(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "note.txt"
        source.write_text("")
        out = tmp_path / "out"
        out.mkdir()
        (out / "note.md").write_text("from an earlier run")

        with pytest.raises(ConversionError, match="empty result"):
            convert(source, output=out, skip_existing=True)

    def test_failed_in_memory_conversion_raises(self) -> None:
        with pytest.raises(ConversionError):
            convert(b"", suffix=".txt")


class TestBatch:
    def test_folder_writes_the_sibling_output(self, tmp_path: Path) -> None:
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "a.txt").write_text("alpha")
        (docs / "empty.txt").write_text("")

        result = twomarkdown.convert(docs)

        assert isinstance(result, BatchResult)
        assert (result.converted, result.failed) == (1, 1)
        assert "alpha" in (tmp_path / "docs_2markdown" / "a.md").read_text()

    def test_zip_is_a_batch(self, tmp_path: Path) -> None:
        archive = tmp_path / "pack.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("a.txt", "alpha")
            handle.writestr("b.txt", "beta")

        result = convert(archive)

        assert isinstance(result, BatchResult)
        assert result.converted == 2
        with pytest.raises(ValueError, match="zip"):
            convert(archive.read_bytes(), suffix=".zip")


class TestSettingsAreRestored:
    def test_after_a_batch(self, tmp_path: Path) -> None:
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "a.txt").write_text("alpha")
        before = _settings()

        convert(
            docs,
            ocr=False,
            ocr_backend="ollama",
            pdf_ocr=False,
            describe_figures=False,
            workers=2,
            skip_existing=False,
        )

        assert _settings() == before

    def test_after_an_exception(self, tmp_path: Path, note: Path) -> None:
        not_a_folder = tmp_path / "taken"
        not_a_folder.write_text("")
        before = _settings()

        with pytest.raises(FileExistsError):
            convert(note, output=not_a_folder, ocr=False, clean=False)

        assert _settings() == before

    def test_unknown_backend(self, note: Path) -> None:
        with pytest.raises(ValueError, match="ocr_backend"):
            convert(note, ocr_backend="olama")


    def test_no_worker_is_left_behind_by_a_file_timeout(
        self, note: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = processor._convert_source_to_markdown

        def slow(source_path: Path, **kwargs) -> str:
            time.sleep(0.3)
            return real(source_path, **kwargs)

        monkeypatch.setattr(processor, "_convert_source_to_markdown", slow)
        monkeypatch.setattr(conversion_config, "file_timeout_sec", 0.05)

        assert "Hello library" in convert(note)
        assert conversion_config.file_timeout_sec == 0.05


class TestThreads:
    def test_overlapping_calls_keep_their_own_options(
        self, note: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = processor._convert_source_to_markdown
        first_inside = threading.Event()
        second_inside = threading.Event()
        release_first = threading.Event()
        seen: list[list[bool]] = []

        def recording(source_path: Path, **kwargs) -> str:
            # Runs on the batch's own worker thread, so calls are told apart by
            # arrival: the first one blocks while the second tries to get in.
            flags = [conversion_config.ocr_enabled]
            seen.append(flags)
            if len(seen) == 1:
                first_inside.set()
                release_first.wait(10)
            else:
                second_inside.set()
            flags.append(conversion_config.ocr_enabled)
            return real(source_path, **kwargs)

        monkeypatch.setattr(processor, "_convert_source_to_markdown", recording)
        before = conversion_config.ocr_enabled

        first = threading.Thread(target=convert, args=(note,), kwargs={"ocr": False})
        second = threading.Thread(target=convert, args=(note,), kwargs={"ocr": True})
        first.start()
        assert first_inside.wait(10)
        second.start()
        overlapped = second_inside.wait(0.5)
        release_first.set()
        first.join(10)
        second.join(10)

        assert not overlapped
        assert seen == [[False, False], [True, True]]
        assert conversion_config.ocr_enabled is before

    def test_waits_for_the_desktop_server_engine_lock(self, note: Path) -> None:
        from twomarkdown.server import jobs

        results: list[str] = []
        worker = threading.Thread(target=lambda: results.append(convert(note)))
        with jobs._ENGINE_LOCK:
            worker.start()
            worker.join(0.5)
            assert worker.is_alive()
        worker.join(10)

        assert results


class TestPdfAssets:
    def test_in_memory_result_has_no_dangling_links(self, tmp_path: Path) -> None:
        source = tmp_path / "report (1).pdf"
        image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 200, 200))
        image.clear_with(120)
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((72, 72), "Quarterly report with enough native text. " * 2)
            page.insert_image(fitz.Rect(72, 200, 372, 500), pixmap=image)
            doc.save(source)

        written = convert(source, output=tmp_path / "out", ocr=False)
        in_memory = convert(source, ocr=False)

        assert "](report (1)_assets/" in written
        assert "_assets/" not in in_memory
        assert "report (1)-" not in in_memory
        assert "Quarterly report" in in_memory

    def test_keeps_figure_descriptions(self) -> None:
        content = (
            "---\nsource: a.pdf\n---\n## Page 1\n\n"
            "### Figura 1.1\n\n![Figura p1-1](a_assets/a-fig-p1-1.png)\n\n"
            "> **Figura (descripción generada):** a plot\n\n"
            "### Figura 1.2\n\n![Figura p1-2](a_assets/a-fig-p1-2.png)\n"
        )

        text = _detached_markdown(content, "a")

        assert "a plot" in text
        assert "Figura 1.2" not in text
        assert "a_assets" not in text

    def test_leaves_the_documents_own_links_alone(self) -> None:
        text = convert(b"keep this ![x](document_assets/p.png) sentence", suffix=".txt")

        assert "keep this ![x](document_assets/p.png) sentence" in text

    def test_suffix_cannot_be_a_path(self) -> None:
        with pytest.raises(ValueError, match="suffix"):
            convert(b"x", suffix="a/b")


def test_import_stays_light_and_submodules_import() -> None:
    code = (
        "import sys, twomarkdown\n"
        "assert not {'twomarkdown.api', 'fitz', 'markitdown'} & set(sys.modules)\n"
        "from tqdm.std import TqdmDefaultWriteLock\n"
        "assert TqdmDefaultWriteLock.mp_lock is None\n"
        "import twomarkdown.batch.processor\n"
        "from twomarkdown import convert\n"
    )

    subprocess.run([sys.executable, "-c", code], check=True)
