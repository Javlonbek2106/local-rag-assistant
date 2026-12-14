"""M4.5.1.7: nothing of this application goes to Hugging Face unless an administrator says so for the one command that
downloads models (`python -m rag models download`, RAG_HF_ONLINE=1). Every case runs with the assistant disabled and
enabled. What is shown is what the processes DID on the network (every name looked up, every connection opened:
tests/netwatch), not what their settings say. (docs/local-ai-runtime.md)"""

import importlib.util
import json
import re
from pathlib import Path

import pytest

from rag import config
from tests.hf_support import clean_environment, run, watched

NEEDS_LIBRARIES = pytest.mark.skipif(  # (the CI installs neither: these tests load the real model libraries)
    any(importlib.util.find_spec(name) is None for name in ("docling", "transformers")),
    reason="needs docling and transformers (requirements.txt)",
)
ASSISTANT = pytest.mark.parametrize("assistant", ["0", "1"], ids=["assistant-off", "assistant-on"])
ONLINE = pytest.mark.parametrize(
    "hf_online", [None, "0", "1", "true", "yes", "2", "01"], ids=["unset", "0", "1", "true", "yes", "2", "01"]
)
MISSING_TOKENIZER = (
    "from rag import ingest, models\n"
    "try:\n"
    "    ingest.build_chunker()\n"
    "except models.ModelNotAvailable as error:\n"
    "    print('MISSING', error)\n"
    "    raise SystemExit(3)\n"
)
NAMES = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY")
SETTING = (
    "import json, os\n"
    "from rag import config\n"
    f"names = {NAMES!r}\n"
    "print(json.dumps([config.HF_ONLINE, config.HF_ONLINE_INVALID, [os.environ[n] for n in names]]))\n"
)

# a one-page PDF with a line of text, made by hand: the layout model has to be asked for before it can be read
PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
    b"4 0 obj<</Length 44>>stream\nBT /F1 18 Tf 20 100 Td (Salom dunyo) Tj ET\nendstream endobj\n"
    b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\ntrailer<</Root 1 0 R/Size 6>>\n%%EOF\n"
)


# ---------- the setting ----------


@ASSISTANT
@ONLINE
def test_the_setting_is_fail_closed_and_the_process_is_offline_whatever_the_environment_says(
    assistant, hf_online, tmp_path
):
    env = clean_environment(tmp_path, assistant, hf_online)
    # an environment that says online:
    env.update(HF_HUB_OFFLINE="0", TRANSFORMERS_OFFLINE="0", HF_HUB_DISABLE_TELEMETRY="0")
    done = run(env, "-c", SETTING)
    assert done.returncode == 0, done.stderr[-1500:]
    online, invalid, forced = json.loads(done.stdout.strip().splitlines()[-1])
    assert online is (hf_online == "1")
    assert invalid == (hf_online if hf_online not in (None, "0", "1") else "")
    assert forced == ["1", "1", "1"]  # even the process that is allowed to download starts offline


def test_a_blank_setting_is_the_default_and_a_padded_one_is_still_one(tmp_path):
    for raw, expected in (("", False), (" 1 ", True), (" 0", False)):
        env = clean_environment(tmp_path, hf_online=raw)
        done = run(env, "-c", "from rag import config; print(config.HF_ONLINE, repr(config.HF_ONLINE_INVALID))")
        assert done.stdout.split() == [str(expected), "''"], (raw, done.stdout, done.stderr[-500:])


# ---------- a model that is not in the cache ----------


@NEEDS_LIBRARIES
@ASSISTANT
@pytest.mark.parametrize("hf_online", [None, "1", "true"], ids=["unset", "1", "invalid"])
def test_a_missing_tokenizer_is_a_clear_error_and_nothing_goes_to_the_network(assistant, hf_online, tmp_path):
    """Even RAG_HF_ONLINE=1 does not make an ordinary process download: only the command for it does."""
    env = clean_environment(tmp_path, assistant, hf_online)
    done = run(env, "-c", MISSING_TOKENIZER)
    assert done.returncode == 3, done.stdout[-800:] + done.stderr[-1500:]
    message = done.stdout
    assert config.TOKENIZER in message and "RAG_HF_ONLINE=1" in message and "python -m rag models download" in message
    assert watched(env) == []


@NEEDS_LIBRARIES
@ASSISTANT
def test_a_missing_layout_model_is_a_clear_error_and_nothing_goes_to_the_network(assistant, tmp_path):
    pdf = tmp_path / "salom.pdf"
    pdf.write_bytes(PDF)
    env = clean_environment(tmp_path, assistant)
    code = (
        "from pathlib import Path\n"
        "from rag import ingest, models\n"
        "from docling.datamodel.base_models import InputFormat\n"
        "from docling.datamodel.pipeline_options import PdfPipelineOptions\n"
        "from docling.document_converter import DocumentConverter, PdfFormatOption\n"
        "options = PdfPipelineOptions()\n"
        "converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})\n"
        "try:\n"
        f"    ingest.convert(converter, Path({str(pdf)!r}))\n"
        "except models.ModelNotAvailable as error:\n"
        "    print('MISSING', error)\n"
        "    raise SystemExit(3)\n"
    )
    done = run(env, "-c", code)
    assert done.returncode == 3, done.stdout[-800:] + done.stderr[-1500:]
    assert re.search(r"docling-project/\S+", done.stdout) and "python -m rag models download" in done.stdout
    assert watched(env) == []


@NEEDS_LIBRARIES
@ASSISTANT
def test_a_missing_reranker_is_a_clear_error_and_nothing_goes_to_the_network(assistant, tmp_path):
    env = clean_environment(tmp_path, assistant)
    env["RAG_RERANK_MODEL"] = "BAAI/bge-reranker-v2-m3"
    code = (
        "from rag import models, rerank\n"
        "try:\n"
        "    rerank.scores('q', ['t'])\n"
        "except models.ModelNotAvailable as error:\n"
        "    print('MISSING', error)\n"
        "    raise SystemExit(3)\n"
    )
    done = run(env, "-c", code)
    assert done.returncode == 3, done.stdout[-800:] + done.stderr[-1500:]
    assert "BAAI/bge-reranker-v2-m3" in done.stdout and watched(env) == []


# ---------- the command that downloads ----------


@ASSISTANT
@pytest.mark.parametrize(
    "hf_online,word", [(None, "RAG_HF_ONLINE=1"), ("0", "RAG_HF_ONLINE=1"), ("true", "neither 0 nor 1")]
)
def test_the_download_command_refuses_without_the_permission_and_goes_nowhere(assistant, hf_online, word, tmp_path):
    env = clean_environment(tmp_path, assistant, hf_online)
    done = run(env, "-m", "rag", "models", "download", "tokenizer")
    assert done.returncode != 0 and word in done.stdout + done.stderr
    assert watched(env) == []
    assert not list((tmp_path / "empty-hf").rglob("*.json"))


@NEEDS_LIBRARIES
@ASSISTANT
def test_the_check_command_reports_what_is_missing_without_a_network(assistant, tmp_path):
    env = clean_environment(tmp_path, assistant)
    done = run(env, "-m", "rag", "models", "check", "tokenizer")
    assert done.returncode == 1 and "MISSING" in done.stdout and config.TOKENIZER in done.stdout
    assert watched(env) == []


def test_an_unknown_model_name_is_an_error(tmp_path):
    done = run(clean_environment(tmp_path), "-m", "rag", "models", "check", "everything")
    assert done.returncode != 0 and "tokenizer" in done.stdout + done.stderr


# ---------- no other way to Hugging Face ----------

ALLOWED = {  # the only files that name a Hugging Face loader, and why
    "rag/models.py": "the download and check commands",
    "rag/ingest.py": "the tokenizer of the chunker (offline; a missing one is explained)",
    "rag/rerank.py": "the optional reranker (offline; a missing one is explained)",
}
LOADERS = re.compile(r"from_pretrained|snapshot_download|hf_hub_download|HfApi|huggingface_hub|\.from_hub|hf_hub_url")


def test_only_the_known_files_load_models_from_hugging_face():
    root = Path(config.ROOT)
    found = {}
    for folder in ("rag", "eval", "scripts"):
        for path in sorted((root / folder).rglob("*.py")):
            names = LOADERS.findall(path.read_text(encoding="utf-8", errors="replace"))
            if names:
                found[path.relative_to(root).as_posix()] = sorted(set(names))
    assert set(found) <= set(ALLOWED), f"a new place that can reach Hugging Face: {found}"


def test_every_allowed_file_still_has_such_a_call():
    root = Path(config.ROOT)
    for name in ALLOWED:
        assert LOADERS.search((root / name).read_text(encoding="utf-8")), f"{name} no longer needs its entry"
