"""M4.5.1.7 with the real models: a real ingest from the real Hugging Face cache of this computer, and a real download
into a cache of its own. Enable with RAG_INTEGRATION=1. The download tests also need the internet and a deliberate
RAG_TEST_HF_DOWNLOAD=1: they connect to huggingface.co for the model files of the tokenizer (a few megabytes) and
nothing else; the other tests connect to nothing. What each process did on the network is what tests/netwatch
recorded."""

import os
import shutil
from pathlib import Path

import pytest

from rag import config
from tests.fixtures.make_samples import make_samples
from tests.hf_support import clean_environment, run, watched

pytestmark = pytest.mark.integration
ASSISTANT = pytest.mark.parametrize("assistant", ["0", "1"], ids=["assistant-off", "assistant-on"])
CACHE = Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface")
HUGGING_FACE = ("huggingface.co", "hf.co")  # and the hosts that serve its files (cdn-lfs.huggingface.co, *.hf.co)

INGEST_ALL = """
import json, sys
from pathlib import Path
from rag import ingest
converter, chunker = ingest.build_pipeline()
counts = {}
for path in sorted(Path(sys.argv[1]).iterdir()):
    if ingest.is_supported(path):
        counts[path.name] = len(ingest.extract_items(converter, chunker, path))
print("COUNTS", json.dumps(counts))
"""


def have_models():
    """The models are in the cache and Tesseract (which Docling asks for before it loads its OCR) is installed."""
    if not (Path(config.TESSERACT).exists() or shutil.which(config.TESSERACT)):
        return False
    hub = CACHE / "hub"
    return all((hub / f"models--{name}").exists() for name in (config.TOKENIZER.replace("/", "--"),
                                                                "docling-project--docling-layout-heron"))


@ASSISTANT
def test_ingest_of_every_kind_of_document_works_from_the_cache_and_connects_to_nothing(assistant, tmp_path):
    if not have_models():
        pytest.skip("this computer has no Tesseract, or its Hugging Face cache has no tokenizer / Docling models")
    samples = make_samples(tmp_path / "samples")
    env = clean_environment(tmp_path, assistant, cache=CACHE)
    done = run(env, "-c", INGEST_ALL, str(samples), timeout=900)
    assert done.returncode == 0, done.stdout[-800:] + done.stderr[-2500:]
    counts = __import__("json").loads(done.stdout.split("COUNTS", 1)[1])
    assert counts and all(chunks > 0 for chunks in counts.values()), counts  # (pdf, scanned pdf, docx, xlsx, md, ...)
    assert watched(env) == []  # not one name looked up, not one connection that was not to this computer


@ASSISTANT
def test_the_check_command_finds_the_models_in_the_cache_without_a_network(assistant, tmp_path):
    if not have_models():
        pytest.skip("this computer has no Tesseract, or its Hugging Face cache has no tokenizer / Docling models")
    env = clean_environment(tmp_path, assistant, cache=CACHE)
    done = run(env, "-m", "rag", "models", "check", "tokenizer", "docling", timeout=600)
    assert done.returncode == 0, done.stdout[-800:] + done.stderr[-1500:]
    assert "ok       tokenizer" in done.stdout and "ok       docling" in done.stdout
    assert watched(env) == []


# ---------- a real download, then the offline work from what it fetched ----------

download_only = pytest.mark.skipif(
    os.getenv("RAG_TEST_HF_DOWNLOAD") != "1", reason="set RAG_TEST_HF_DOWNLOAD=1 (internet)"
)


@download_only
@ASSISTANT
def test_the_download_command_is_the_only_thing_that_connects_and_what_it_fetched_works_offline(assistant, tmp_path):
    cache = tmp_path / "hf-cache"
    env = clean_environment(tmp_path, assistant, hf_online="1", cache=cache)
    done = run(env, "-m", "rag", "models", "download", "tokenizer", timeout=900)
    assert done.returncode == 0, done.stdout[-800:] + done.stderr[-2500:]
    said = done.stdout + done.stderr
    assert "NETWORK" in said and "huggingface.co" in said and config.TOKENIZER in said
    contacted = watched(env)
    assert contacted and all(item.get("name", item["host"]).endswith(HUGGING_FACE) for item in contacted), contacted
    assert {item["port"] for item in contacted if item["kind"] == "connect"} == {443}
    assert any(item["kind"] == "dns" and item["host"] == "huggingface.co" for item in contacted)
    assert (cache / "hub" / f"models--{config.TOKENIZER.replace('/', '--')}").exists()
    # the cache is now enough: the same models, the default (offline) setting, no network at all
    quiet = clean_environment(tmp_path / "again", assistant, cache=cache)
    Path(quiet["NETWATCH_LOG"]).parent.mkdir(parents=True, exist_ok=True)
    again = run(quiet, "-m", "rag", "models", "check", "tokenizer")
    assert again.returncode == 0 and "ok       tokenizer" in again.stdout, again.stdout + again.stderr[-1500:]
    chunker = run(quiet, "-c", "from rag import ingest; ingest.build_chunker(); print('CHUNKER-OK')")
    assert "CHUNKER-OK" in chunker.stdout, chunker.stderr[-1500:]
    assert watched(quiet) == []


@download_only
def test_an_ordinary_process_does_not_download_even_when_the_permission_is_given(tmp_path):
    cache = tmp_path / "hf-cache"
    env = clean_environment(tmp_path, "0", hf_online="1", cache=cache)
    code = (
        "from rag import models, ingest\n"
        "try:\n"
        "    ingest.build_chunker()\n"
        "except models.ModelNotAvailable:\n"
        "    print('NOT-DOWNLOADED')\n"
    )
    done = run(env, "-c", code)
    assert "NOT-DOWNLOADED" in done.stdout and watched(env) == [] and not cache.exists()
