"""A document's text, as Markdown.

The one place the conversion library is named. Replacing it means rewriting `extract`;
no caller changes and no business rule moves (FR-025).

Nothing here knows about mail. It takes bytes and a filename — whether they came from an
attachment, an archive entry or a test fixture is not its business (Constitution XIII).

The library is imported inside the function, not at module scope, so the service runs
without it: `make install` adds it as the `docling` group, `uv sync --no-group docling` leaves
it out, and without it `extract` declines rather than failing (research D7).
"""

import importlib.util
import logging
import os
from pathlib import Path

log = logging.getLogger("exchange_mail")

#: What the converter handles. Anything else is stored unconverted rather than attempted —
#: an executable or an unknown binary should never reach a document parser at all.
CONVERTIBLE_SUFFIXES = frozenset(
    {".pdf", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt",
     ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".webp",
     ".html", ".htm", ".md", ".txt", ".csv", ".xml", ".adoc"}
)

#: Use the same languages when installing the OCR models and running inference.
OCR_LANGUAGES = ["en"]

MODELS_DIRNAME = "models"

_converter = None


def is_convertible(filename: str) -> bool:
    """Whether this file is worth offering to the converter at all."""
    return Path(filename).suffix.lower() in CONVERTIBLE_SUFFIXES


def is_installed() -> bool:
    """Whether the converter is installed, asked without loading it.

    Exists so the caller can tell "this format is not supported" from "nobody ran
    make start" — `extract` returns None for both, and the two are recorded as
    different states because an operator needs to tell a policy decision from a missing
    install (data-model.md).

    Asked of the package finder, which imports nothing: the service asks this of every
    attachment and must not take on the library's weight to answer (`converter_process`).
    """
    return importlib.util.find_spec("docling") is not None


def models_for(database_path: Path) -> Path:
    """Find the shared models directory next to the mailbox directory."""
    return database_path.resolve().parent.parent / MODELS_DIRNAME


def extract(content: bytes, filename: str, models_root: Path) -> str | None:
    """The document's text as Markdown, or None if it cannot be produced.

    None means "no Markdown, and that is not a failure": an unsupported format, or the
    converter not installed. A genuine conversion failure raises, so the caller can tell
    the two apart and record the right state.

    The bytes are written to a temporary file because the library reads paths, not
    buffers. It lands inside the working directory and is removed either way (FR-020).
    """
    if not is_convertible(filename):
        return None

    converter = _load_converter(models_root)
    if converter is None:
        return None

    import tempfile

    suffix = Path(filename).suffix.lower()
    temporary_directory = models_root.parent / "mailbox" / "tmp"
    temporary_directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    handle, temporary_name = tempfile.mkstemp(suffix=suffix, dir=temporary_directory)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(content)
        return converter.convert(str(temporary_path)).document.export_to_markdown()
    finally:
        temporary_path.unlink(missing_ok=True)


def _load_converter(models_root: Path):
    """Build the converter once, or return None when the library is not installed.

    Raises when the library is installed but cannot be loaded — that is a fault for the log,
    not an absence to record quietly.

    Retain text and table structure while discarding presentation styles.
    """
    global _converter
    if _converter is not None:
        return _converter

    # Models must live inside the project (Constitution XI). Left alone the libraries write
    # to ~/.cache and ~/.EasyOCR, and they read these variables at import time, so they are
    # set before the import below.
    #
    # Assigned, never read — not `setdefault`. Reading would let a stray variable in the
    # session decide where a background service keeps two gigabytes, and launchd does not
    # reproduce a session anyway (FR-032a). The service always uses its own paths.
    os.environ["DOCLING_ARTIFACTS_PATH"] = str(models_root / "docling")
    os.environ["EASYOCR_MODULE_PATH"] = str(models_root / "easyocr")
    os.environ["HF_HOME"] = str(models_root / "huggingface")

    # "Not installed" is asked of the package finder, not inferred from an ImportError. An
    # installed library that fails to import is broken, not absent: swallowing that once
    # recorded a broken import as a missing install and kept its traceback out of the log.
    # The failed import had also left pandas half-initialised in the process, so every
    # later attempt failed too, and collection stalled for seventeen hours on one message.
    if not is_installed():
        return None

    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        AcceleratorDevice,
        AcceleratorOptions,
        EasyOcrOptions,
        PdfPipelineOptions,
    )
    from docling.document_converter import (
        DocumentConverter,
        ImageFormatOption,
        PdfFormatOption,
    )

    # Use OCR only when a page has no usable text layer.
    ocr_options = EasyOcrOptions(
        lang=OCR_LANGUAGES,
        model_storage_directory=str(models_root / "easyocr"),
        # Never fetch during a cycle. `make start` puts the models in place ahead of
        # time precisely so a background service never stops to download it — and a cycle
        # that quietly stalls on a network fetch is worse than one that fails and says so.
        # A missing model raises, which is recorded as a failed conversion.
        download_enabled=False,
        # Recognition keeps its own switch and does not follow the pipeline's accelerator
        # below, so the two are set together. The reason is there.
        use_gpu=False,
    )
    pipeline = PdfPipelineOptions(
        do_ocr=True,
        ocr_options=ocr_options,
        # Run background conversions on the CPU to avoid retaining Metal buffers.
        accelerator_options=AcceleratorOptions(device=AcceleratorDevice.CPU),
    )
    _converter = DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline),
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=pipeline),
        }
    )
    return _converter
