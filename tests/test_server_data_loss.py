"""Regression tests for data loss in desktop jobs, watched syncs and re-reads."""

from __future__ import annotations

import importlib
import threading
import time
import zipfile
from pathlib import Path

import fitz
import pytest

from twomarkdown.batch import processor
from twomarkdown.batch.manifest import Manifest, file_checksum
from twomarkdown.config import conversion_config, figure_config, llm_config
from twomarkdown.server import jobs, presets, syncs
from twomarkdown.server.schemas import (
    Job,
    JobFileState,
    JobRetryRequest,
    Pipeline,
    Preset,
    Sync,
)

app_module = importlib.import_module("twomarkdown.server.app")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    state = tmp_path / "_state"
    state.mkdir()
    monkeypatch.setattr(presets, "PRESETS_DIR", state)
    monkeypatch.setattr(presets, "PRESETS_FILE", state / "presets.json")
    monkeypatch.setattr(syncs, "SYNCS_FILE", state / "syncs.json")
    monkeypatch.setattr(jobs, "HISTORY_DIR", state)
    monkeypatch.setattr(jobs, "HISTORY_FILE", state / "jobs_history.json")
    monkeypatch.setattr("twomarkdown.batch.estimate._default_config_dir", lambda: state)
    monkeypatch.setattr(conversion_config, "write_export_report", False)
    monkeypatch.setattr(processor, "_convert_source_to_markdown", _fake_convert)
    monkeypatch.setattr(
        presets,
        "get_preset",
        lambda _id: Preset(id="p", name="p", builtin=False, pipeline=Pipeline()),
    )
    yield
    syncs.stop_all()
    jobs.shutdown()
    jobs._jobs.clear()


def _fake_convert(source_path: Path, **_kwargs) -> str:
    return f"CONTENT of {source_path.name}: {source_path.read_bytes().decode()}\n"


def _run_job(path: Path, out: Path) -> Job:
    job = jobs.create_job(
        path=str(path),
        inspect_id=None,
        output=str(out),
        pipeline=Pipeline(),
        mode="once",
    )
    jobs._jobs[job.job_id].thread.join(timeout=30)
    return job


def _sync_run(input_dir: Path, out: Path) -> None:
    sync = Sync(id="s", input=str(input_dir), output=str(out), preset_id="p")
    thread = app_module._run_sync_job(sync)
    if thread:
        thread.join(timeout=30)


def _same_stem_folder(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "in"
    src.mkdir()
    (src / "T.txt").write_text("from txt")
    (src / "T.csv").write_text("from csv")
    return src, tmp_path / "out"


def test_job_keeps_both_same_stem_files(tmp_path: Path) -> None:
    src, out = _same_stem_folder(tmp_path)
    job = _run_job(src, out)

    assert job.ok == 2
    assert "from txt" in (out / "T.txt.md").read_text()
    assert "from csv" in (out / "T.csv.md").read_text()
    assert all(f.output_path for f in job.files)


def test_retry_after_restart_writes_the_disambiguated_name(tmp_path: Path) -> None:
    src, out = _same_stem_folder(tmp_path)
    job = _run_job(src, out)
    jobs._jobs.clear()
    index = next(f.index for f in job.files if f.path.endswith("T.csv"))
    (out / "T.csv.md").unlink()

    jobs.retry(job.job_id, JobRetryRequest(file_index=index))

    assert (out / "T.csv.md").exists()
    assert not (out / "T.md").exists()


def test_sync_converts_only_new_or_changed_sources(tmp_path: Path) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_text("a1")
    out = src / "md"
    _sync_run(src, out)
    first = (out / "a.md").read_text()

    (src / "b.txt").write_text("b1")
    before = len(jobs._jobs)
    _sync_run(src, out)

    assert (out / "a.md").read_text() == first
    assert "b1" in (out / "b.md").read_text()
    new_job = list(jobs._jobs.values())[before:]
    assert [Path(f.path).name for f in new_job[0].job.files] == ["b.txt"]

    _sync_run(src, out)
    assert len(jobs._jobs) == before + 1, "nothing changed, so no job"


def test_sync_never_overwrites_an_edited_output(tmp_path: Path) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_text("a1")
    out = tmp_path / "out"
    _sync_run(src, out)
    (out / "a.md").write_text("MY EDIT")

    (src / "a.txt").write_text("a2")
    _sync_run(src, out)
    _sync_run(src, out)

    assert (out / "a.md").read_text() == "MY EDIT"


def test_sync_updates_an_unedited_output(tmp_path: Path) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_text("a1")
    out = tmp_path / "out"
    _sync_run(src, out)
    (src / "a.txt").write_text("a2")
    _sync_run(src, out)

    assert "a2" in (out / "a.md").read_text()


def test_sync_keeps_an_existing_output_name_when_a_same_stem_file_arrives(
    tmp_path: Path,
) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "T.txt").write_text("from txt")
    out = tmp_path / "out"
    _sync_run(src, out)
    (out / "T.md").write_text("MY EDIT")

    (src / "T.csv").write_text("from csv")
    _sync_run(src, out)

    assert (out / "T.md").read_text() == "MY EDIT"
    assert "from csv" in (out / "T.csv.md").read_text()


def test_change_during_conversion_is_converted_on_the_next_run(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_text("a1")
    out = tmp_path / "out"

    def _convert_then_change(source_path: Path, **kwargs) -> str:
        markdown = _fake_convert(source_path)
        source_path.write_text("a2")
        return markdown

    monkeypatch.setattr(processor, "_convert_source_to_markdown", _convert_then_change)
    _sync_run(src, out)
    monkeypatch.setattr(processor, "_convert_source_to_markdown", _fake_convert)
    _sync_run(src, out)

    assert "a2" in (out / "a.md").read_text()


def test_burst_of_changes_coalesces_into_one_running_and_one_pending(
    tmp_path: Path,
) -> None:
    release = threading.Event()
    started: list[int] = []

    def _runner(_sync):
        started.append(1)
        release.wait(5)

    syncs.set_job_runner(_runner)
    # Only the converting thread: real filesystem events would add their own.
    watcher = syncs._Watcher(
        Sync(id="s", input=str(tmp_path), output=str(tmp_path / "md"), preset_id="p")
    )
    watcher._worker.start()
    watcher.notify()
    _wait_for(lambda: len(started) == 1)
    for _ in range(5):
        watcher.notify()
    release.set()
    _wait_for(lambda: len(started) == 2)
    time.sleep(0.3)

    assert len(started) == 2
    watcher.stop()
    watcher._worker.join(timeout=5)


def test_watch_filter_ignores_the_output_folder(tmp_path: Path) -> None:
    sync = Sync(id="s", input=str(tmp_path), output=str(tmp_path / "md"), preset_id="p")
    watcher = syncs._Watcher(sync)
    from watchfiles import Change

    assert not watcher._watches(Change.added, str(tmp_path.resolve() / "md" / "a.md"))
    assert watcher._watches(Change.added, str(tmp_path.resolve() / "a.txt"))


def test_watcher_expands_tilde(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    watcher = syncs._Watcher(
        Sync(id="s", input="~/scans", output="~/md", preset_id="p")
    )

    assert watcher.sync.input == str(tmp_path / "scans")
    assert watcher.sync.output == str(tmp_path / "md")


def _wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never met"
        time.sleep(0.02)


# -- page re-read ------------------------------------------------------------


def _page_runtime(tmp_path: Path, monkeypatch, body: str) -> tuple[jobs._Runtime, Path]:
    pdf = tmp_path / "doc.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(pdf)
    doc.close()
    out = tmp_path / "out"
    out.mkdir()
    md = out / "doc.md"
    md.write_text(f'---\nsource: "doc.pdf"\n---\n\n{body}', encoding="utf-8")
    job = Job(
        job_id="page-job",
        status="done",
        output=str(out),
        pipeline=Pipeline(),
        mode="once",
        input=str(pdf),
        files=[
            JobFileState(
                index=0, path=str(pdf), status="ok", kind="pdf", output_path=str(md)
            )
        ],
    )
    rt = jobs._Runtime(job=job, input_root=tmp_path, files=[pdf])
    jobs._jobs[job.job_id] = rt
    monkeypatch.setattr(
        "twomarkdown.converter.ocr.ocr_image_bytes",
        lambda *a, **k: "new text",
    )
    monkeypatch.setattr("twomarkdown.agents.page_review.review_enabled", lambda: False)
    return rt, md


def test_page_reread_keeps_tables_after_the_ocr_text(
    tmp_path: Path, monkeypatch
) -> None:
    table = "### Table (page 1)\n\n| a |\n|---|\n| 1 |\n"
    body = f"## Page 1\n\n### OCR\n\nold text\n\n{table}"
    rt, md = _page_runtime(tmp_path, monkeypatch, body)

    jobs._retry_single_page(rt, 0, 1)

    content = md.read_text()
    assert "### Table (page 1)" in content and "| 1 |" in content
    assert "new text" in content and "old text" not in content


def test_page_reread_keeps_a_native_text_page(tmp_path: Path, monkeypatch) -> None:
    body = (
        "## Page 1\n\nNATIVE PROSE\n\n### Table (page 1)\n\n| a |\n\n"
        "### Figura 1.1\n\n![f](doc_assets/f.png)\n"
    )
    rt, md = _page_runtime(tmp_path, monkeypatch, body)

    jobs._retry_single_page(rt, 0, 1)

    content = md.read_text()
    for kept in ("NATIVE PROSE", "### Table (page 1)", "doc_assets/f.png", "new text"):
        assert kept in content
    assert content.index("NATIVE PROSE") < content.index("### OCR")
    assert content.index("new text") < content.index("### Table")


def test_page_reread_keeps_the_trailing_image_index(
    tmp_path: Path, monkeypatch
) -> None:
    index = "## Embedded images\n\n- Page 1: ![x](x.png)\n"
    body = f"## Page 1\n\n### OCR\n\nold\n\n{index}"
    rt, md = _page_runtime(tmp_path, monkeypatch, body)

    jobs._retry_single_page(rt, 0, 1)

    assert "## Embedded images" in md.read_text()


def test_saved_edit_guard_survives_a_restart(tmp_path: Path, monkeypatch) -> None:
    rt, md = _page_runtime(tmp_path, monkeypatch, "## Page 1\n\n### OCR\n\nold\n")
    jobs._persist_history(rt.job)
    jobs.write_page("page-job", 0, 1, "## Page 1\n\n### OCR\n\nEDITED\n")
    jobs._jobs.clear()

    with pytest.raises(jobs.UnsavedPageEditError):
        jobs.retry("page-job", JobRetryRequest(file_index=0, page=1))
    assert "EDITED" in md.read_text()

    jobs.retry("page-job", JobRetryRequest(file_index=0, page=1, confirm=True))
    jobs._jobs.clear()
    jobs.retry("page-job", JobRetryRequest(file_index=0, page=1))


# -- processor ---------------------------------------------------------------


def test_figure_cache_is_keyed_by_the_figure_model(tmp_path: Path, monkeypatch) -> None:
    from twomarkdown.converter import figures as figures_mod

    image = tmp_path / "fig.png"
    image.write_bytes(b"png-bytes")
    monkeypatch.setattr(
        figures_mod,
        "extract_figures",
        lambda *_a, **_k: [
            figures_mod.Figure(
                page_number=1, index=1, path=image, rect=(0, 0, 1, 1), kind="raster"
            )
        ],
    )
    monkeypatch.setattr(llm_config, "llm_enabled", True)
    monkeypatch.setattr(figure_config, "describe_figures_llm", True)
    monkeypatch.setattr(llm_config, "vision_model", "ollama:page-model")
    current = {"model": "ollama:first"}
    monkeypatch.setattr(
        "twomarkdown.agents.image_ocr.effective_figure_model",
        lambda: current["model"],
    )
    monkeypatch.setattr(
        "twomarkdown.converter.ocr.describe_image_bytes",
        lambda _bytes, language=None: f"caption by {current['model']}",
    )

    def _run() -> str:
        markdown, _ = processor._inline_pdf_figures(
            "## Page 1\n",
            tmp_path / "doc.pdf",
            assets_dir=tmp_path,
            output_root=tmp_path,
            output_dir=tmp_path,
            cancel=None,
        )
        return markdown

    assert "caption by ollama:first" in _run()
    current["model"] = "ollama:second"
    assert "caption by ollama:second" in _run()


def test_failed_page_ocr_is_not_reported_as_ok(tmp_path: Path, monkeypatch) -> None:
    pdf = tmp_path / "scan.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(pdf)
    doc.close()
    monkeypatch.setattr(processor, "inspect_pdf", lambda _p: None)

    def _boom(*_a, **_k):
        raise RuntimeError("cloud quota exhausted")

    monkeypatch.setattr(processor.pdf_ocr, "extract_pages", _boom)

    with pytest.raises(processor.ConversionError, match="cloud quota exhausted"):
        processor._compose_pdf("native scraps", pdf, ocr_fn=lambda _b: "")


def test_failed_compose_without_ocr_is_a_warning(tmp_path: Path, monkeypatch) -> None:
    from twomarkdown.converter import ocr as ocr_mod

    pdf = tmp_path / "digital.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(pdf)
    doc.close()
    monkeypatch.setattr(processor, "inspect_pdf", lambda _p: None)
    monkeypatch.setattr(processor.pdf_ocr, "should_fallback", lambda *_a, **_k: False)

    def _boom(**_k):
        raise RuntimeError("compose broke")

    monkeypatch.setattr(processor.pdf_ocr, "compose_pdf_markdown", _boom)
    ocr_mod.begin_engine_record()

    text, _ = processor._compose_pdf("native", pdf, ocr_fn=lambda _b: "")

    assert text == "native"
    assert "compose broke" in (ocr_mod.soft_failure_reason() or "")


# -- found by review ---------------------------------------------------------


@pytest.mark.parametrize("fails", [False, True])
def test_edit_saved_during_a_sync_conversion_survives_later_runs(
    tmp_path: Path, monkeypatch, fails: bool
) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_text("a1")
    out = tmp_path / "out"
    _sync_run(src, out)

    def _edit_meanwhile(source_path: Path, **_kwargs) -> str:
        (out / "a.md").write_text("MY EDIT")
        if fails:
            raise RuntimeError("boom")
        return _fake_convert(source_path)

    (src / "a.txt").write_text("a2")
    monkeypatch.setattr(processor, "_convert_source_to_markdown", _edit_meanwhile)
    _sync_run(src, out)
    monkeypatch.setattr(processor, "_convert_source_to_markdown", _fake_convert)
    _sync_run(src, out)

    assert (out / "a.md").read_text() == "MY EDIT"


def test_sync_finishes_a_timed_out_partial_output(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(conversion_config, "file_timeout_sec", 0.3)
    monkeypatch.setattr(conversion_config, "timeout_safety_factor", 0.001)
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_text("a1")
    out = tmp_path / "out"
    _sync_run(src, out)

    clean = processor._clean

    def _slow_clean(markdown: str) -> str:
        time.sleep(0.8)
        return clean(markdown)

    (src / "a.txt").write_text("a2")
    monkeypatch.setattr(processor, "_clean", _slow_clean)
    _sync_run(src, out)
    _wait_for(lambda: processor.INCOMPLETE_MARKER in (out / "a.md").read_text())
    time.sleep(0.3)
    monkeypatch.setattr(processor, "_clean", clean)
    monkeypatch.setattr(conversion_config, "file_timeout_sec", 60)
    _sync_run(src, out)

    content = (out / "a.md").read_text()
    assert "a2" in content and processor.INCOMPLETE_MARKER not in content


def test_job_keeps_a_zip_member_apart_from_its_namesake(tmp_path: Path) -> None:
    src = tmp_path / "in"
    (src / "a").mkdir(parents=True)
    (src / "a" / "x.txt").write_text("loose")
    with zipfile.ZipFile(src / "a.zip", "w") as archive:
        archive.writestr("x.txt", "zipped")
    out = tmp_path / "out"

    _run_job(src, out)

    bodies = "".join(
        p.read_text() for p in out.rglob("*.md") if ".unzipped" not in p.parts
    )
    assert "loose" in bodies and "zipped" in bodies


def test_names_differing_only_in_case_do_not_collide(tmp_path: Path) -> None:
    planned = processor.plan_output_paths(
        [tmp_path / "T.txt", tmp_path / "t.csv"], tmp_path, tmp_path / "out"
    )

    assert len({str(p).casefold() for p in planned.values()}) == 2


def test_sync_still_updates_a_file_after_a_page_reread(
    tmp_path: Path, monkeypatch
) -> None:
    rt, md = _page_runtime(tmp_path, monkeypatch, "## Page 1\n\n### OCR\n\nold\n")
    manifest = Manifest(md.parent / ".2markdown-manifest.json")
    source = rt.files[0]
    manifest.record(source, status="ok", output=md, output_checksum=file_checksum(md))

    jobs._retry_single_page(rt, 0, 1)

    reloaded = Manifest(manifest.path)
    assert not processor.is_user_edited(reloaded, source, md)


def test_empty_page_reread_keeps_the_old_text(tmp_path: Path, monkeypatch) -> None:
    rt, md = _page_runtime(tmp_path, monkeypatch, "## Page 1\n\n### OCR\n\nold text\n")
    monkeypatch.setattr("twomarkdown.converter.ocr.ocr_image_bytes", lambda *a, **k: "")

    jobs.retry(rt.job.job_id, JobRetryRequest(file_index=0, page=1))

    assert "old text" in md.read_text()
    assert rt.job.files[0].status == "warn"
