#!/usr/bin/env bash
# Only fetch models used by the PDF and image pipeline.
set -euo pipefail
cd "$(dirname "$0")/.."
export DOCLING_ARTIFACTS_PATH="$PWD/models/docling"
export EASYOCR_MODULE_PATH="$PWD/models/easyocr"
export HF_HOME="$PWD/models/huggingface"
mkdir -p "$DOCLING_ARTIFACTS_PATH" "$EASYOCR_MODULE_PATH" "$HF_HOME"

.venv/bin/python - <<'PYTHON'
import os
from pathlib import Path

from exchange_mail.markdownify_attachment import OCR_LANGUAGES

print("Preparing document models. The first download may take several minutes.", flush=True)
from docling.utils.model_downloader import download_models

download_models(
    output_dir=Path(os.environ["DOCLING_ARTIFACTS_PATH"]),
    with_code_formula=False,
    with_picture_classifier=False,
    with_rapidocr=False,
)

print("Preparing OCR...", flush=True)
import easyocr

easyocr.Reader(
    OCR_LANGUAGES,
    gpu=False,
    model_storage_directory=os.environ["EASYOCR_MODULE_PATH"],
    download_enabled=True,
    verbose=False,
)
print("Document conversion and OCR are ready.")
PYTHON
