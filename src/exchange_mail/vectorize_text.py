"""Passages into vectors: the one place the embedding model is named.

Infrastructure, in the sense `markdownify_attachment` is: it takes text and returns numbers,
and knows nothing about mail, indexes or relevance. Replacing the model means rewriting this
file and nothing else.

The multilingual embedding model runs locally.

Everything heavy is imported inside the functions, so the service starts and searches on a
machine that has never run `make start`. Until it does, `available()` is false
and search answers from the full-text index alone (FR-018) — the same shape of promise
`markdownify_attachment` already makes about document conversion.
"""

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

#: Both OCR and search use the models directory next to the mailbox.
HUGGINGFACE_DIRNAME = "huggingface"

#: Longest passage the model reads. Text past it is ignored by the model rather than by us;
#: passages are divided well below this, so it only bounds a pathological one.
MAXIMUM_TOKENS = 512

#: How many passages to embed at once. Bounds memory during a full build without leaving the
#: accelerator idle between passages.
BATCH_SIZE = 32

#: What this model expects in front of a document and a query. E5 models are trained with
#: these and score measurably worse without them; a model that wants none uses empty strings.
DOCUMENT_PREFIX = "passage: "
QUERY_PREFIX = "query: "

#: Use the CPU to keep GPU memory available between queries.
EMBEDDING_DEVICE = "cpu"

_loaded: dict = {}


def _load(model_name: str, models_root: Path):
    """The tokenizer and model, loaded once per process, or None where they are unavailable.

    Returns None rather than raising: a machine without the weights is an expected state, not
    a fault, and every caller treats it as "no semantic matching" rather than as an error.
    """
    if model_name in _loaded:
        return _loaded[model_name]

    # Set, not defaulted: an inherited HF_HOME would put weights outside the project and
    # make what the service loads depend on whose shell started it (Constitution XI).
    os.environ["HF_HOME"] = str(models_root / HUGGINGFACE_DIRNAME)
    try:
        import torch
        from transformers import AutoModel, AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(model_name, local_files_only=True)
        model = AutoModel.from_pretrained(model_name, local_files_only=True)
        model.train(False)  # inference mode: no dropout, no batch-norm updates
        model.to(EMBEDDING_DEVICE)
        log.info("embedding model %s ready on %s", model_name, EMBEDDING_DEVICE)
        _loaded[model_name] = (tokenizer, model, EMBEDDING_DEVICE, torch)
    except Exception as error:  # noqa: BLE001 — absence is a state, not a failure
        log.info("no embedding model (%s); search will match words only", type(error).__name__)
        _loaded[model_name] = None
    return _loaded[model_name]


def available(model_name: str, models_root: Path) -> bool:
    """Whether meaning-based matching can happen at all on this machine."""
    return _load(model_name, models_root) is not None


def model_identity(model_name: str) -> str:
    """What to record against the index this model builds.

    Vectors from two models compare arithmetically but mean nothing together, so the index
    records what produced it and is rebuilt when that changes (FR-022a). The name is the whole
    identity: a given model produces the same vectors for the same text.
    """
    return model_name


def vectorize(passages: list[str], model_name: str, models_root: Path, is_query: bool = False):
    """Passages as unit vectors, one row each, or None where no model is installed.

    Mean-pooled over the tokens that are not padding, then normalised to unit length so that a
    dot product is a cosine — which is what makes the search a single matrix multiply.
    """
    if not passages:
        return None
    loaded = _load(model_name, models_root)
    if loaded is None:
        return None
    tokenizer, model, device, torch = loaded

    prefix = QUERY_PREFIX if is_query else DOCUMENT_PREFIX
    rows = []
    for start in range(0, len(passages), BATCH_SIZE):
        batch = [prefix + passage for passage in passages[start:start + BATCH_SIZE]]
        encoded = tokenizer(
            batch, padding=True, truncation=True, max_length=MAXIMUM_TOKENS, return_tensors="pt"
        ).to(device)
        with torch.no_grad():
            hidden = model(**encoded).last_hidden_state
        mask = encoded["attention_mask"].unsqueeze(-1).float()
        pooled = (hidden * mask).sum(1) / mask.sum(1)
        rows.append(torch.nn.functional.normalize(pooled, dim=-1).float().cpu())
    return torch.cat(rows).numpy()
