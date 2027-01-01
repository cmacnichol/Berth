from pathlib import Path

import pytest

from berth.llama_server import (
    DEFAULT_CACHE_RAM_MIB,
    PROFILE,
    build_command,
    prompt_cache_bytes,
    read_program,
)
from berth.profile import EffectiveProfile

PROGRAM = ("/bin/llama-server",)


def profile(**changes: object) -> EffectiveProfile:
    settings = {
        "task": "chat",
        "context_length": 8192,
        "parallel": 4,
        "drafting": False,
        "draft": None,
        "gpu_layers": None,
        "idle_unload_s": 900,
        "keep_loaded": "no",
        "memory_gb": None,
    }
    return EffectiveProfile(**(settings | changes))


def build(
    model: str = "/m/a.gguf",
    projector: Path | None = None,
    draft: Path | None = None,
    simple_draft: bool = False,
    engine_options: dict | None = None,
    table: Path | None = None,
    **changes: object,
) -> list[str]:
    return build_command(
        PROGRAM,
        port=9100,
        alias="coder",
        model=Path(model),
        projector=projector,
        draft=draft,
        profile=profile(**changes),
        engine_options=engine_options,
        simple_draft=simple_draft,
        table=table,
    )


def test_a_plain_profile() -> None:
    assert build() == [
        *("/bin/llama-server", "--host", "127.0.0.1", "--port", "9100"),
        *("--model", str(Path("/m/a.gguf")), "--alias", "coder", "--fit", "off"),
        # What one request gets, times the requests in parallel.
        *("--ctx-size", "32768", "--parallel", "4"),
        *("--cache-ram", "2048"),
    ]


@pytest.mark.parametrize(
    ("changes", "added"),
    [
        ({"gpu_layers": 0}, ["--n-gpu-layers", "0"]),
        ({"gpu_layers": "all"}, ["--n-gpu-layers", "all"]),
        ({"projector": Path("p.gguf")}, ["--mmproj", "p.gguf"]),
        ({"draft": Path("d.gguf")}, ["--model-draft", "d.gguf"]),
        ({"table": Path("t a.gguf")}, ["--ple", "t a.gguf"]),
        ({"table": Path("t,1.gguf")}, ["--ple", '"t,1.gguf"']),
        ({"table": Path('a"b.gguf')}, ["--ple", '"a""b.gguf"']),
        (
            {"projector": Path("p.gguf"), "table": Path("t.gguf")},
            ["--mmproj", "p.gguf", "--ple", "t.gguf"],
        ),
    ],
)
def test_optional_settings_follow_what_every_load_has(changes: dict, added: list[str]) -> None:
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
    plain = build(parallel=parallel)
    plain[plain.index("--cache-ram") + 1] = "0"
    added = [option, "--batch-size", "8192", "--ubatch-size", "8192"]
    assert build(task=task, parallel=parallel) == plain + added


def test_chat_keeps_the_engines_batch_sizes() -> None:
    assert not {"--batch-size", "--ubatch-size"} & set(build(task="chat"))


def test_a_value_stays_one_argument_whatever_it_contains() -> None:
    model = "/m/a b --host 0.0.0.0 {port}.gguf"
    arguments = build(model=model)
    assert len(arguments) == len(build())
    assert str(Path(model)) in arguments


def test_the_program_may_have_words_before_the_options() -> None:
    assert read_program(r'"C:\Program Files\llama\llama.exe" serve') == (
        r"C:\Program Files\llama\llama.exe",
        "serve",
    )


@pytest.mark.parametrize(
    "text",
    ["", "llama-server --host 0.0.0.0", "llama-server -m x", "llama-server {port}"],
)
def test_the_program_comes_without_options(text: str) -> None:
    with pytest.raises(ValueError):
        read_program(text)


def test_a_models_options_follow_everything_else() -> None:
    options = (("swa-full", True), ("threads", 4), ("mlock", False))
    added = ["--swa-full", "--threads", "4"]
    draft = {"draft": Path("d.gguf"), "simple_draft": True}
    assert build(options=options, **draft) == build(**draft) + added
    assert build(options=options, task="rerank") == build(task="rerank") + added


def test_the_engines_options_and_a_models() -> None:
    engine = {"threads": 4, "swa-full": True, "temp": 0.5}
    assert build(engine_options=engine) == [
        *build(),
        "--threads",
        "4",
        "--swa-full",
        "--temp",
        "0.5",
    ]
    # The model's come over the engine's, and false leaves one out.
    options = (("swa-full", False), ("threads", 8))
    assert build(engine_options=engine, options=options) == [
        *build(),
        *("--temp", "0.5", "--threads", "8"),
    ]


def test_the_batch_sizes_of_the_engine_do_not_reach_embeddings() -> None:
    engine = {"ubatch-size": 256}
    built = build(engine_options=engine, task="embeddings")
    # llama-server takes the last one.
    assert built[len(built) - built[::-1].index("--ubatch-size")] == "8192"
    own = build(engine_options=engine, task="embeddings", options=(("ubatch-size", 512),))
    assert own[-2:] == ["--ubatch-size", "512"]


@pytest.mark.parametrize(
    ("engine", "own", "mib"),
    [
        ({}, {}, DEFAULT_CACHE_RAM_MIB),
        ({"cache-ram": 100}, {}, 100),
        ({"cache-ram": 100}, {"cache-ram": 0}, 0),
        ({}, {"cache-ram": 512}, 512),
        # Left out, also the engine's: Berth's limit applies, never the engine's own 8192.
        ({"cache-ram": 100}, {"cache-ram": False}, DEFAULT_CACHE_RAM_MIB),
        ({"cache-ram": False}, {}, DEFAULT_CACHE_RAM_MIB),
    ],
)
def test_the_prompt_cache_is_given_once_and_counted(engine: dict, own: dict, mib: int) -> None:
    options = tuple(own.items())
    built = build(engine_options=engine, options=options)
    assert built.count("--cache-ram") == 1
    assert built[built.index("--cache-ram") + 1] == str(mib)
    assert prompt_cache_bytes(profile(options=options), engine) == mib * 1_048_576
    for task in ("embeddings", "rerank"):
        built = build(engine_options=engine, options=options, task=task)
        assert built[built.index("--cache-ram") + 1] == "0"
        assert prompt_cache_bytes(profile(task=task, options=options), engine) == 0


# What the blocked list of before had, and what writes prompts to disk.
@pytest.mark.parametrize(
    "name",
    [
        *("tools", "tools-runtime", "agent", "allow-unauthenticated-tools", "video-ffmpeg-dir"),
        *("mcp-servers-config", "mcp-servers-json", "ui-mcp-proxy", "webui-mcp-proxy"),
        *("host", "port", "reuse-port", "api-prefix", "path", "service-sock", "alias"),
        *("connect", "connect-code", "rpc", "cors-origins", "media-path", "ssl-key-file"),
        *("media-allow-private-urls", "api-key", "api-key-file", "hf-token"),
        *("model", "model-url", "hf-repo", "docker-repo", "shard", "ple", "models-dir"),
        *("mmproj", "mmproj-url", "mmproj-auto", "no-mmproj", "no-mmproj-auto"),
        *("gpt-oss-20b-default", "embd-gemma-default", "fim-qwen-7b-spec"),
        *("ctx-size", "parallel", "gpu-layers", "n-gpu-layers", "embedding", "reranking"),
        *("fit", "fit-target", "kv-unified", "kv-unified-per-slot"),
        *("no-slots", "sleep-idle-seconds", "log-file", "lookup-cache-dynamic"),
        *("model-draft", "spec-draft-model", "hf-repo-draft", "spec-type", "spec-default"),
        *("log-prompts-dir", "cache-disk", "slot-save-path", "lora", "control-vector"),
        *("chat-template-file", "override-tensor", "device", "an-option-of-a-later-version"),
    ],
)
def test_an_option_that_is_not_offered_is_refused(name: str) -> None:
    assert name not in {option.name for option in PROFILE.options}
    problem = PROFILE.problem(name, "a-given-value")
    assert problem is not None and problem.startswith(("is not allowed: ", "is not an option"))
    assert "a-given-value" not in problem


def test_the_reason_is_given() -> None:
    assert PROFILE.problem("log-prompts-dir", "/x") == (
        "is not allowed: it would write parts of requests to disk"
    )
    assert PROFILE.problem("threds", 4) == "is not an option that Berth offers for llama-server"


@pytest.mark.parametrize(
    ("name", "good", "bad"),
    [
        ("cache-ram", [0, 8192], [-1, "512", 0.5, True]),
        ("sse-ping-interval", [-1, 10], [-2, "10", True]),
        ("ctx-checkpoints", [0, 32], [-1, True]),
        ("swa-full", [True, False], [1, "on"]),
        ("cache-type-k", ["q8_0"], ["q9", True]),
        ("top-p", [0, 0.5, 1], [1.5, -0.1, "0.5"]),
    ],
)
def test_the_values_of_an_option(name: str, good: list, bad: list) -> None:
    for value in [*good, False]:
        assert PROFILE.problem(name, value) is None
    for value in bad:
        assert PROFILE.problem(name, value) is not None


def test_each_option_says_what_a_form_needs() -> None:
    names = [option.name for option in PROFILE.options]
    assert len(names) == len(set(names))
    assert {"cache-ram", "sse-ping-interval", "ctx-checkpoints", "swa-full"} <= set(names)
    for option in PROFILE.options:
        assert option.help and option.when_left_out
        assert option.kind != "choice" or option.choices
        assert PROFILE.problem(option.name, False) is None
