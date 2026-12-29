"""What holds for the support profiles of every engine type: limits, options that exclude each
other, and which names share a load."""

from typing import Any

import pytest

from berth import basalt, llama_server, mlx_serve, omlx_options, rapid_mlx, splash
from berth.profile import EngineProfile, Layer, resolve_profile
from berth.support import LARGEST_WHOLE, SupportProfile

COMMAND_LINES = [
    llama_server.PROFILE,
    mlx_serve.PROFILE,
    basalt.PROFILE,
    splash.PROFILE,
    rapid_mlx.PROFILE,
]


@pytest.mark.parametrize("support", [*COMMAND_LINES, omlx_options.PROFILE], ids=lambda p: p.engine)
def test_every_whole_number_has_a_maximum(support: SupportProfile) -> None:
    for option in support.options:
        if option.kind == "whole number" and not option.choices:
            assert option.maximum is not None
            assert option.problem(int(option.maximum) + 1) is not None, option.name


def test_more_than_an_engine_can_read_is_refused() -> None:
    assert llama_server.PROFILE.problem("threads", LARGEST_WHOLE + 1) == (
        f"must be a whole number, at most {LARGEST_WHOLE}"
    )
    assert llama_server.PROFILE.problem("threads", LARGEST_WHOLE) is None
    assert llama_server.PROFILE.problem("n-cpu-moe", 1001) is not None
    assert mlx_serve.PROFILE.problem("max-tokens", 2**32) is not None


def test_a_size_of_nothing_is_refused() -> None:
    """To mlx-serve, 0 means no limit."""
    for value in (0, "0", "0GB"):
        assert mlx_serve.PROFILE.problem("prefix-cache-mem", value) is not None
    assert mlx_serve.PROFILE.problem("prefix-cache-mem", "1GB") is None


@pytest.mark.parametrize(
    ("name", "value", "taken"),
    [
        ("mtp-fixed-depth", 8, True),
        ("mtp-fixed-depth", 9, False),
        ("mtp-adaptive-max-depth", 9, False),
        ("index-cache-freq", 0, True),
        ("index-cache-freq", 1, False),
        ("index-cache-freq", 2, True),
        ("turboquant-kv-bits", 4.0, True),
        ("turboquant-kv-bits", 4.0000001, False),
        ("dflash-draft-quant-weight-bits", 4, True),
        ("dflash-draft-quant-weight-bits", 4.0, False),
        ("gpu-power-limit-w", 1, False),
    ],
)
def test_limits_of_omlx(name: str, value: float, taken: bool) -> None:
    assert (omlx_options.option_problem(name, value) is None) is taken


@pytest.mark.parametrize(
    ("support", "first", "second"),
    [
        (mlx_serve.PROFILE, ("w8a8", True), ("no-w8a8", True)),
        (llama_server.PROFILE, ("cpu-moe", True), ("n-cpu-moe", 4)),
        (splash.PROFILE, ("reasoning-effort", "low"), ("default-reasoning-effort", "high")),
    ],
    ids=["mlx-serve", "llama-server", "splash"],
)
def test_options_that_exclude_each_other(
    support: SupportProfile, first: tuple[str, Any], second: tuple[str, Any]
) -> None:
    for one, other in ((first, second), (second, first)):
        # Over the engine's, the model's alone is given.
        assert support.merge(dict([one]), dict([other])) == dict([other])
        # A false one switches nothing on, so it replaces nothing.
        assert support.merge(dict([one]), {other[0]: False}) == dict([one])
        layers = [
            Layer("workload w", EngineProfile(options=dict([other]))),
            Layer("default of model m", EngineProfile(options=dict([one]))),
        ]
        profile, problems = resolve_profile(
            layers,
            engine="e",
            allowed=["options"],
            context=None,
            opposites=support.opposites,
        )
        assert problems == [] and profile is not None and profile.options == (other,)
    both = EngineProfile(options=dict([first, second]))
    profile, problems = resolve_profile(
        [Layer("workload w", both)],
        engine="e",
        allowed=["options"],
        context=None,
        opposites=support.opposites,
    )
    assert profile is None and "exclude each other" in problems[0]
    assert support.clashes(dict([first, second]))


@pytest.mark.parametrize(
    ("support", "engine", "own"),
    [
        (llama_server.PROFILE, {}, {"swa-full": False}),
        (llama_server.PROFILE, {"cache-ram": 4096}, {"cache-ram": 4096}),
        (llama_server.PROFILE, {}, {"cache-ram": 2048}),
        (mlx_serve.PROFILE, {}, {"no-mtp": False}),
        (mlx_serve.PROFILE, {"log-level": "warn"}, {"log-level": "warn"}),
        (mlx_serve.PROFILE, {"temp": 1}, {"temp": 1.0}),
        (basalt.PROFILE, {"prompt-cache-mb": 1}, {"prompt-cache-mb": 1}),
        (basalt.PROFILE, {}, {"no-wired-limit": False, "max-tokens": False}),
        (basalt.PROFILE, {}, {"max-tokens": 65536}),
        (splash.PROFILE, {"gpu-share": 60}, {"gpu-share": 60}),
        (splash.PROFILE, {}, {"kv-format": "int8", "activations": "auto"}),
    ],
)
def test_what_changes_nothing_makes_no_second_load(
    support: SupportProfile, engine: dict[str, Any], own: dict[str, Any]
) -> None:
    assert support.load_options(engine, own) == support.load_options(engine, {})


def test_what_switches_off_the_engines_option_makes_a_second_load() -> None:
    engine = {"disable-ane": True, "gpu-share": 60}
    own = {"disable-ane": False}
    assert splash.PROFILE.merge(engine, own) == {"gpu-share": 60}
    assert splash.PROFILE.load_options(engine, own) != splash.PROFILE.load_options(engine, {})


@pytest.mark.parametrize(
    "module", [llama_server, mlx_serve, basalt, splash, rapid_mlx], ids=lambda m: m.__name__
)
def test_a_program_in_a_folder_with_a_space_is_quoted(module: Any) -> None:
    path = "/opt/my engines/server"
    assert module.read_program(f'"{path}"') == (path,)


def test_an_object_of_json_is_checked_and_written_one_way() -> None:
    profile = llama_server.PROFILE
    name = "chat-template-kwargs"
    assert profile.problem(name, '{"key": 1}') is None
    for wrong in ("[1]", "key", '{"a": NaN}', 1, True):
        assert profile.problem(name, wrong) == "must be an object of JSON, as text"
    one = profile.load_options(None, {name: '{"b": 2, "a": 1}'})
    assert one == profile.load_options(None, {name: '{"a":1,"b":2}'})
