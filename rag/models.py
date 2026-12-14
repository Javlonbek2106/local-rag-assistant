"""Model files from Hugging Face: never fetched while the application runs, fetched once on purpose.

rag/config.py makes every process of the application offline (HF_HUB_OFFLINE, TRANSFORMERS_OFFLINE) before any model
library is imported, whatever the environment says and the assistant enabled or not. A model that is not in the cache is
then an error that says so (`ModelNotAvailable`), not a connection to huggingface.co. The only way to download is

    RAG_HF_ONLINE=1 python -m rag models download [tokenizer] [docling] [reranker]

which lifts the offline setting for its own process only, and only when RAG_HF_ONLINE is exactly 1; `python -m rag
models check` says, with no network at all, which of them the cache has. (docs/local-ai-runtime.md)
"""
import contextlib
import logging
import os
import re
import sys

from rag import config

log = logging.getLogger(__name__)
HOW = "python -m rag models download"
# what huggingface_hub raises (it is not imported here: that would be the first import of it) when it may not connect
OFFLINE_MISS = {"LocalEntryNotFoundError", "OfflineModeIsEnabled"}
REPOSITORY = re.compile(r"models/([\w.-]+/[\w.-]+)")


class ModelNotAvailable(RuntimeError):
    """A model is not in the local cache and nothing was downloaded."""


def not_available(error, model=None):
    """ModelNotAvailable for a failure that is a model missing from the cache while offline, else None."""
    seen, missed, found = set(), False, None
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        missed = missed or type(error).__name__ in OFFLINE_MISS
        found = found or REPOSITORY.search(str(error))
        error = error.__cause__ or error.__context__
    if not missed:
        return None
    named = model or (found.group(1) if found else "a model file")
    return ModelNotAvailable(
        f"Model {named} is not in the local cache, and downloading is off (no connection to Hugging Face was made). "
        f"Download it once, with RAG_HF_ONLINE=1: {HOW} (docs/local-ai-runtime.md)"
    )


@contextlib.contextmanager
def explaining(model=None):
    """A model that is missing from the cache is reported as ModelNotAvailable; every other failure is left as it is."""
    try:
        yield
    except Exception as error:  # noqa: BLE001
        missing = not_available(error, model)
        if missing is None:
            raise
        raise missing from None


def report_setting():
    """Said once at the start of a process that is not the download command."""
    if config.HF_ONLINE_INVALID:
        log.warning("RAG_HF_ONLINE=%.40r is neither 0 nor 1: Hugging Face stays off", config.HF_ONLINE_INVALID)
    elif config.HF_ONLINE:
        log.warning("RAG_HF_ONLINE=1 only allows `%s`; this process stays offline", HOW)


# ---------- the models ----------


def _tokenizer():
    from rag import ingest

    ingest.build_chunker()
    return config.TOKENIZER


def _docling():
    from docling.datamodel.base_models import InputFormat

    from rag import ingest

    converter, _chunker = ingest.build_pipeline()
    with explaining():
        converter.initialize_pipeline(InputFormat.PDF)  # the layout and table models, as the first PDF would load them
    return "Docling layout and table models"


def _reranker():
    if not config.RERANK_MODEL:
        return None
    from rag import rerank

    rerank.load()
    return config.RERANK_MODEL


STEPS = {"tokenizer": _tokenizer, "docling": _docling, "reranker": _reranker}


def _label(name):
    """Which model a group is, in words."""
    return {"tokenizer": config.TOKENIZER, "docling": "Docling layout and table models",
            "reranker": config.RERANK_MODEL or "no reranker is configured"}[name]


def _chosen(names):
    unknown = [name for name in names if name not in STEPS]
    if unknown:
        raise ValueError(f"unknown model group {unknown[0]!r}; the groups are: {', '.join(STEPS)}")
    return list(names) or list(STEPS)


def check(names):
    """Which models the cache has, with no network. Prints one line each; True when none is missing."""
    complete = True
    for name in _chosen(names):
        try:
            found = STEPS[name]()
        except ModelNotAvailable as missing:
            complete = False
            print(f"MISSING  {name}: {missing}")
        else:
            print(f"ok       {name}: {found}" if found else f"skipped  {name}: not configured")
    return complete


def download(names):
    """Fetch the models into the cache. The one place that lifts the offline setting, for this process only."""
    if config.HF_ONLINE_INVALID:
        raise ValueError(
            f"RAG_HF_ONLINE={config.HF_ONLINE_INVALID[:40]!r} is neither 0 nor 1: nothing is downloaded. "
            "Set RAG_HF_ONLINE=1 for this command"
        )
    if not config.HF_ONLINE:
        raise ValueError(f"downloading is off: nothing is downloaded. Set RAG_HF_ONLINE=1 for this one command ({HOW})")
    chosen = _chosen(names)
    if "huggingface_hub" in sys.modules or "transformers" in sys.modules:
        raise RuntimeError(f"a model library was loaded before the offline setting could be lifted: run `{HOW}` itself")
    os.environ["HF_HUB_OFFLINE"] = os.environ["TRANSFORMERS_OFFLINE"] = "0"  # (telemetry stays off)
    listing = ", ".join(f"{name} ({_label(name)})" for name in chosen)
    print(f"NETWORK: this command connects to huggingface.co to download: {listing}", flush=True)
    for name in chosen:
        print(f"downloading {name} ({_label(name)}) ...", flush=True)
        found = STEPS[name]()
        print(f"ok       {name}: {found}" if found else f"skipped  {name}: not configured", flush=True)
    print("done. From now on the application works offline from the cache (python -m rag models check).")


def main(argv):
    usage = f"usage: python -m rag models download|check [{'|'.join(STEPS)}]..."
    if not argv or argv[0] not in ("download", "check"):
        print(usage)
        return 2
    try:
        if argv[0] == "check":
            return 0 if check(argv[1:]) else 1
        download(argv[1:])
        return 0
    except ValueError as refused:
        print(f"error: {refused}", file=sys.stderr)
        return 2
    except ModelNotAvailable as missing:
        print(f"error: {missing}", file=sys.stderr)
        return 1
