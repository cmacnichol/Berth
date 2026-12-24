from pathlib import Path

import pytest

from berth.command_template import split_command
from berth.llama_server import build_command, check_command, listen_host, prompt_cache_bytes
from berth.profile import EffectiveProfile

TEMPLATE = split_command(
    "/bin/llama-server --host 127.0.0.1 --port {port} --model {model} --alias {alias} "
    "--fit off --cache-ram 0 --ctx-size {total_context} --parallel {parallel}"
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


def build(
    model: str = "/m/a.gguf",
    projector: Path | None = None,
    draft: Path | None = None,
    simple_draft: bool = False,
    **changes: object,
) -> list[str]:
    return build_command(
        TEMPLATE,
        port=9100,
        alias="coder",
        model=Path(model),
        projector=projector,
        draft=draft,
        profile=profile(**changes),
        simple_draft=simple_draft,
    )


def test_a_plain_profile() -> None:
    assert build() == [
        *("/bin/llama-server", "--host", "127.0.0.1", "--port", "9100"),
        *("--model", str(Path("/m/a.gguf")), "--alias", "coder", "--fit", "off"),
        *("--cache-ram", "0"),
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


def test_the_kind_of_draft_is_named_only_for_an_ordinary_one() -> None:
    draft = Path("d.gguf")
    named = build(draft=draft, simple_draft=True)
    assert named == [*build(draft=draft), "--spec-type", "draft-simple"]
    # A real engine crashed with a kind and no draft.
    assert build(simple_draft=True) == build()


@pytest.mark.parametrize("parallel", [1, 4])
@pytest.mark.parametrize(
    ("task", "option"), [("embeddings", "--embeddings"), ("rerank", "--rerank")]
)
def test_embeddings_and_rerank_read_a_whole_request_in_one_batch(
    task: str, option: str, parallel: int
) -> None:
    # What one request gets, not the total: 8192 whatever the requests in parallel.
    added = [option, "--batch-size", "8192", "--ubatch-size", "8192", "--cache-ram", "0"]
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


@pytest.mark.parametrize(
    ("extra", "named"),
    [
        ("--kv-unified", "--kv-unified"),
        ("--kv_unified", "--kv-unified"),  # llama-server reads _ as - in a long option
        ("--kv-unified=1", "--kv-unified"),
        ("-kvu", "--kv-unified"),
        ("--api-key-file /k", "--api-key-file"),
        ("--api_key_file /k", "--api-key-file"),
        ("--api-key_file=/k", "--api-key-file"),
        ("--api-key k", "--api-key"),
        ("--api_key k", "--api-key"),
        ("--no_slots", "--no-slots"),
        ("--log-file /l", "--log-file"),
        ("--log-prompts-dir /l", "--log-prompts-dir"),
        ("--model-draft /d", "--model-draft"),
        ("-md /d", "--model-draft"),
        ("--spec_draft_model=/d", "--model-draft"),
        ("-hfd a/b", "--hf-repo-draft"),
        ("--spec-type draft-simple", "--spec-type"),
        ("--spec-default", "--spec-default"),
    ],
)
def test_options_the_template_may_not_contain(extra: str, named: str) -> None:
    with pytest.raises(ValueError, match=f"^must not contain {named}: "):
        check_command((*TEMPLATE, *split_command(extra)))


@pytest.mark.parametrize("extra", ["--no-kv-unified", "-no-kvu", "--slots", "--threads 4"])
def test_options_the_template_may_contain(extra: str) -> None:
    check_command((*TEMPLATE, *split_command(extra)))


def with_cache(option: str) -> tuple[str, ...]:
    return tuple(split_command(" ".join(TEMPLATE).replace("--cache-ram 0", option)))


@pytest.mark.parametrize(
    "option",
    [
        "",
        "--cache-ram",
        "--cache-ram -1",  # no limit
        "--cache-ram 2GB",
        "--cache-ram 0.5",
        "--cache-ram {parallel}",
        "--cache-ram 1024 --cache-ram 1024",
        "--cache-ram 1024 -cram 2048",
        "--no-cache-idle-slots",
    ],
)
def test_the_template_has_to_limit_the_prompt_cache_once(option: str) -> None:
    with pytest.raises(ValueError, match="^must contain --cache-ram once, with the MiB"):
        check_command(with_cache(option))


@pytest.mark.parametrize("option", ["--cache-ram 1024", "--cache_ram 1024", "-cram 1024"])
def test_the_prompt_cache_is_that_of_the_template_and_for_chat(option: str) -> None:
    command = with_cache(option)
    check_command(command)
    assert prompt_cache_bytes(command, "chat") == 1_073_741_824  # MiB, not MB
    assert prompt_cache_bytes(command, "embeddings") == 0
    assert prompt_cache_bytes(command, "rerank") == 0


@pytest.mark.parametrize(
    ("options", "host"),
    [("", "127.0.0.1"), ("--host ::1", "::1"), ("--host=localhost", "localhost")],
)
def test_the_address_an_engine_instance_listens_on(options: str, host: str) -> None:
    assert listen_host(split_command(f"llama-server {options}")) == host
