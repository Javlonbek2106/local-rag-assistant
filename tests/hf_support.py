"""Helpers of the M4.5.1.7 tests: a process of the application started with an environment that says nothing about
Hugging Face, and a record of every name it looked up and every connection it opened that was not to this computer."""

import json
import os
import subprocess
import sys
from pathlib import Path

from rag import config

NETWATCH = Path(__file__).parent / "netwatch"
HF_SETTINGS = (
    "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY", "HF_HOME", "HF_ENDPOINT", "HF_TOKEN",
    "HUGGINGFACE_HUB_CACHE", "TRANSFORMERS_CACHE", "RAG_HF_ONLINE", "RAG_ASSISTANT_ENABLED",
)


def clean_environment(folder, assistant="0", hf_online=None, cache=None):
    """The environment of a process: no Hugging Face setting at all (the application must make it offline itself), the
    watch on, `cache` as the Hugging Face cache (an empty folder when it is not given)."""
    env = {k: v for k, v in os.environ.items() if k not in HF_SETTINGS}
    env.update(
        HF_HOME=str(cache or Path(folder) / "empty-hf"),
        NETWATCH_LOG=str(Path(folder) / "netwatch.jsonl"),
        PYTHONPATH=os.pathsep.join([str(NETWATCH), str(config.ROOT)]),
        RAG_ASSISTANT_ENABLED=assistant,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
    )
    if hf_online is not None:
        env["RAG_HF_ONLINE"] = hf_online
    return env


def watched(env):
    """What the process did on the network, from its NETWATCH_LOG: [{"kind": "dns" | "connect", "host", ...}]."""
    path = Path(env["NETWATCH_LOG"])
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def run(env, *arguments, timeout=300, input_text=None):
    return subprocess.run(
        [sys.executable, *arguments], cwd=config.ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, input=input_text,
    )
