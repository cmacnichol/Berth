from pathlib import Path

import pytest

from berth.llama_server import build_command, split_command
from berth.profile import EffectiveProfile

TEMPLATE = split_command(
    "/bin/llama-server --host 127.0.0.1 --port {port} --model {model} --alias {alias} "
    "--fit off --ctx-size {total_context} --parallel {parallel}"
)


def profile(**changes: object) -> EffectiveProfile:
    settings = {
        "task": "chat",
        "context_length": 8192,
        "parallel": 4,
        "drafting": False,
        "draft": None,
        "gpu_layers": None,
        "idle_unload_s": 900,
        "resident": False,
        "memory_gb": None,
    }
    return EffectiveProfile(**(settings | changes))


def build(model: str = "/m/a.gguf", projector=None, draft=None, **changes: object) -> list[str]:  # noqa: ANN001
    return build_command(
        TEMPLATE,
        port=9100,
        alias="coder",
        model=Path(model),
        projector=projector,
        draft=draft,
        profile=profile(**changes),
    )


def test_a_plain_profile() -> None:
    assert build() == [
        *("/bin/llama-server", "--host", "127.0.0.1", "--port", "9100"),
        *("--model", str(Path("/m/a.gguf")), "--alias", "coder", "--fit", "off"),
        # What one request gets, times the requests in parallel.
        *("--ctx-size", "32768", "--parallel", "4"),
    ]


@pytest.mark.parametrize(
    ("changes", "added"),
    [
        ({"gpu_layers": 0}, ["--n-gpu-layers", "0"]),
        ({"gpu_layers": "all"}, ["--n-gpu-layers", "all"]),
        ({"projector": Path("p.gguf")}, ["--mmproj", "p.gguf"]),
        ({"draft": Path("d.gguf")}, ["--model-draft", "d.gguf"]),
    ],
)
def test_optional_settings_follow_the_template(changes: dict, added: list[str]) -> None:
    assert build(**changes) == build() + added


@pytest.mark.parametrize("parallel", [1, 4])
@pytest.mark.parametrize(
    ("task", "option"), [("embeddings", "--embeddings"), ("rerank", "--rerank")]
)
def test_embeddings_and_rerank_read_a_whole_request_in_one_batch(
    task: str, option: str, parallel: int
) -> None:
    # What one request gets, not the total: 8192 whatever the requests in parallel.
    added = [option, "--batch-size", "8192", "--ubatch-size", "8192"]
    assert build(task=task, parallel=parallel) == build(parallel=parallel) + added


def test_chat_keeps_the_engines_batch_sizes() -> None:
    assert not {"--batch-size", "--ubatch-size"} & set(build(task="chat"))


def test_a_value_stays_one_argument_whatever_it_contains() -> None:
    model = "/m/a b --host 0.0.0.0 {port}.gguf"
    arguments = build(model=model)
    assert len(arguments) == len(TEMPLATE)
    assert str(Path(model)) in arguments


def test_splitting_keeps_quoted_words_and_backslashes() -> None:
    assert split_command(r'"C:\Program Files\llama\llama-server.exe" --port {port} # x') == (
        r"C:\Program Files\llama\llama-server.exe",
        "--port",
        "{port}",
        "#",
        "x",
    )
