"""In-process library API: `twomarkdown.convert()`.

The engine reads its settings from process-global singletons
(`twomarkdown.config`) and keeps one batch's telemetry in a process global too,
so conversions cannot run side by side in one process. Every call is therefore
serialised by one lock that covers applying the options, converting and
restoring them. Threads are safe, not parallel; use processes for parallelism.
"""

from __future__ import annotations

import re
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Literal

from twomarkdown.batch.manifest import Manifest
from twomarkdown.batch.processor import BatchResult, plan_output_paths, process_batch
from twomarkdown.cli import resolve_ocr_backend
from twomarkdown.config import (
    conversion_config,
    figure_config,
    iwork_config,
    llm_config,
    pdf_ocr_config,
)
from twomarkdown.converter import iwork
from twomarkdown.converter.markitdown_converter import ConversionError
from twomarkdown.converter.zip_ingest import is_explodable_zip
from twomarkdown.paths import normalize_batch_input

__all__ = ["BatchResult", "ConversionError", "convert"]

_LOCK = threading.RLock()

# The batch abandons a timed-out worker thread, which would go on reading the
# config and writing files after the lock is gone. So library calls never time
# out; model requests are still bounded by `llm_config.request_timeout_sec`.
# A huge number, not None: None would also turn off `workers`.
_NO_FILE_TIMEOUT = 1e9

_Override = tuple[Any, str, Any]


@contextmanager
def _engine_lock() -> Iterator[None]:
    """This module's lock, plus the desktop server's when it is loaded.

    `server/jobs.py` mutates the same singletons under its own `_ENGINE_LOCK`.
    It is looked up in `sys.modules` so a library user never imports FastAPI.
    The order is always ours first, and the server never takes ours.
    """
    with _LOCK:
        jobs = sys.modules.get("twomarkdown.server.jobs")
        with getattr(jobs, "_ENGINE_LOCK", None) or nullcontext():
            yield


@contextmanager
def _overridden(overrides: list[_Override]) -> Iterator[None]:
    """Set config attributes and put the previous values back, even on errors."""
    previous = [(config, name, getattr(config, name)) for config, name, _ in overrides]
    try:
        for config, name, value in overrides:
            setattr(config, name, value)
        yield
    finally:
        for config, name, value in previous:
            setattr(config, name, value)


def _option_overrides(
    *,
    ocr: bool | None,
    ocr_backend: str | None,
    llm_enabled: bool | None,
    pdf_ocr: bool | None,
    fetch_remote_images: bool | None,
    clean: bool | None,
    tables: bool | None,
    describe_figures: bool | None,
    workers: int | None,
    emit_chunks: bool | None,
) -> list[_Override]:
    """Only the options the caller passed; `None` keeps the configured value."""
    if ocr_backend is not None:
        if ocr_backend not in ("tesseract", "ollama"):
            raise ValueError(f"unknown ocr_backend: {ocr_backend!r}")
        ocr_backend, llm = resolve_ocr_backend(
            ollama=False,
            ocr_backend=ocr_backend,
            llm_enabled=(
                llm_config.llm_enabled if llm_enabled is None else llm_enabled
            ),
        )
        llm_enabled = llm
    requested = [
        (conversion_config, "ocr_enabled", ocr),
        (conversion_config, "ocr_backend", ocr_backend),
        (llm_config, "llm_enabled", llm_enabled),
        (pdf_ocr_config, "pdf_ocr_enabled", pdf_ocr),
        (conversion_config, "fetch_remote_images", fetch_remote_images),
        (conversion_config, "clean_markdown", clean),
        (conversion_config, "extract_tables", tables),
        (conversion_config, "describe_figures", describe_figures),
        (figure_config, "describe_figures_llm", describe_figures),
        (
            conversion_config,
            "parallel_workers",
            None if workers is None else max(1, workers),
        ),
        (conversion_config, "emit_chunks", emit_chunks),
    ]
    return [item for item in requested if item[2] is not None]


def _run_batch(
    source: Path,
    output: Path,
    *,
    overrides: list[_Override],
    single_file: bool,
    skip_existing: bool | None,
    show_progress: bool,
) -> BatchResult:
    if single_file:
        input_dir, only_files = source.parent, [source]
    else:
        input_dir, _, only_files = normalize_batch_input(source)
    dirs: list[_Override] = [
        (conversion_config, "input_dir", input_dir),
        (conversion_config, "output_dir", output),
        (conversion_config, "file_timeout_sec", _NO_FILE_TIMEOUT),
    ]
    with _overridden(overrides + dirs):
        output.mkdir(parents=True, exist_ok=True)
        return process_batch(
            input_dir,
            output,
            only_files=only_files,
            skip_existing=skip_existing,
            show_progress=show_progress,
        )


def _wrote_before(source: Path, output: Path) -> bool:
    """Whether the manifest says `source`, and nothing else, wrote its `.md`.

    The batch alone would also skip on a newer mtime, which lets any `.md` of
    the same name pass for this file's output.
    """
    records = Manifest(output / ".2markdown-manifest.json").records
    record = records.get(str(source))
    planned = str(plan_output_paths([source], source.parent, output)[source])
    return (
        record is not None
        and record.checksum is not None
        and record.output == planned
        and not any(
            other.output == planned
            for key, other in records.items()
            if key != str(source)
        )
    )


def _written_markdown(source: Path, output: Path, result: BatchResult) -> str:
    """The `.md` this run planned for `source`; never one left by an earlier run
    when this run failed."""
    if result.failed or not (result.converted or result.skipped):
        manifest = Manifest(output / ".2markdown-manifest.json")
        record = manifest.records.get(str(source))
        reason = record.error if record and record.error else "nothing was converted"
        raise ConversionError(f"{source.name}: {reason}")
    planned = plan_output_paths([source], source.parent, output)[source]
    return planned.read_text(encoding="utf-8")


def _detached_markdown(content: str, stem: str) -> str:
    """Make a written `.md` stand on its own, once its folder is deleted.

    Drops the frontmatter and the image links the converter itself added into
    `<stem>_assets/`. Generated figure descriptions stay; a figure with none
    goes with its heading.
    """
    if content.startswith("---\n"):
        content = content.split("\n---\n", 1)[-1]
    name = re.escape(stem)
    link = rf"!\[[^\]\n]*\]\({name}_assets/{name}-(?:fig-)?p\d+-\d+\.\w+\)"
    text, figures = re.subn(
        rf"^### Figura \d+\.\d+\n+{link}(?!\n*> )\n*", "", content, flags=re.M
    )
    text, links = re.subn(rf"^(?:- Page \d+: )?{link}\n*", "", text, flags=re.M)
    if not figures + links:
        return content
    text = re.sub(r"^## Embedded images\n+(?=#|\Z)", "", text, flags=re.M)
    return text.rstrip() + "\n"


def _bytes_name(suffix: str | None, filename: str | None) -> str:
    name = Path(filename).name if filename else ""
    if suffix:
        dotted = suffix if suffix.startswith(".") else f".{suffix}"
        if Path(dotted).name != dotted:
            raise ValueError(f"not a file suffix: {suffix!r}")
        return f"{Path(name).stem or 'document'}{dotted}"
    if not Path(name).suffix:
        raise ValueError("bytes need suffix= or a filename= with an extension")
    return name


def _is_batch(source: Path) -> bool:
    """Folders and explodable zips produce many files; an iWork bundle is one."""
    if iwork_config.iwork_enabled and iwork.is_iwork_bundle(source):
        return False
    if source.is_dir():
        return True
    return conversion_config.explode_zip and is_explodable_zip(source)


def convert(
    source: str | Path | bytes,
    *,
    output: str | Path | None = None,
    suffix: str | None = None,
    filename: str | None = None,
    ocr: bool | None = None,
    ocr_backend: Literal["tesseract", "ollama"] | None = None,
    llm_enabled: bool | None = None,
    pdf_ocr: bool | None = None,
    fetch_remote_images: bool | None = None,
    clean: bool | None = None,
    tables: bool | None = None,
    describe_figures: bool | None = None,
    skip_existing: bool | None = None,
    workers: int | None = None,
    emit_chunks: bool | None = None,
    show_progress: bool = False,
) -> str | BatchResult:
    """Convert a file, bytes or folder to Markdown.

    - A file or bytes returns the markdown body and writes nothing. Images cut
      from a PDF have nowhere to live, so their links are left out.
    - A file with `output=` writes there like the CLI does and returns the
      written `.md` (frontmatter and asset links included). It reconverts unless
      `skip_existing=True` and an earlier run wrote it from the same content.
    - A folder or `.zip` writes `output` (default: sibling `*_2markdown`) and
      returns a `BatchResult`; a bad file is counted there, not raised.

    Options left as `None` keep the value from `twomarkdown.config`.

    Raises:
        ConversionError: a single file or bytes could not be converted.
        FileNotFoundError: `source` does not exist.
        ValueError: bytes without a type, an option that does not apply, or an
            `output=` that would overwrite the source.
    """
    options = {
        "ocr": ocr,
        "ocr_backend": ocr_backend,
        "llm_enabled": llm_enabled,
        "pdf_ocr": pdf_ocr,
        "fetch_remote_images": fetch_remote_images,
        "clean": clean,
        "tables": tables,
        "describe_figures": describe_figures,
        "workers": workers,
        "emit_chunks": emit_chunks,
    }
    with tempfile.TemporaryDirectory(
        prefix="twomarkdown-", ignore_cleanup_errors=True
    ) as scratch:
        if isinstance(source, bytes | bytearray | memoryview):
            if output is not None:
                raise ValueError("bytes cannot be combined with output=")
            path = Path(scratch).resolve() / _bytes_name(suffix, filename)
            path.write_bytes(source)
        else:
            if suffix is not None or filename is not None:
                raise ValueError("suffix= and filename= are only for bytes")
            path = Path(source).resolve()
            if not path.exists():
                raise FileNotFoundError(path)

        with _engine_lock():
            overrides = _option_overrides(**options)
            batch = _is_batch(path)
            if batch and isinstance(source, bytes | bytearray | memoryview):
                raise ValueError("a zip holds many files; pass its path instead")

            if batch or output is not None:
                target = (
                    Path(output).resolve()
                    if output is not None
                    else normalize_batch_input(path)[1]
                )
                if not batch:
                    planned = plan_output_paths([path], path.parent, target)[path]
                    if planned == path:
                        raise ValueError(f"output= would overwrite {path.name}")
                    skip_existing = bool(skip_existing) and _wrote_before(path, target)
                result = _run_batch(
                    path,
                    target,
                    overrides=overrides,
                    single_file=not batch,
                    skip_existing=skip_existing,
                    show_progress=show_progress,
                )
                if batch:
                    return result
                return _written_markdown(path, target, result)

            target = Path(scratch).resolve() / "out"
            no_report: _Override = (conversion_config, "write_export_report", False)
            result = _run_batch(
                path,
                target,
                overrides=[*overrides, no_report],
                single_file=True,
                skip_existing=False,
                show_progress=show_progress,
            )
            return _detached_markdown(
                _written_markdown(path, target, result), path.stem
            )
