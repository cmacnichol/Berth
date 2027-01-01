import json
import os
import sys
from pathlib import Path

import pytest
from conftest import Files, reasons

from berth.entries import Entries
from berth.host_config import LlamaServerEngine
from berth.model_files import FileProblem, ModelFolders
from berth.problems import ConfigError
from berth.profile import EffectiveProfile
from berth.resolve import check, switching

pytestmark = pytest.mark.usefixtures("no_child")


def fatal(files: Files) -> str:
    with pytest.raises(ConfigError) as stop:
        files.check()
    return str(stop.value)


def workload(files: Files, **profile: object) -> None:
    files.store["workloads"]["coding"]["profile"] = profile


# --- What applies to a name ---


def test_workloads_and_aliases_resolve(files: Files) -> None:
    checked = files.check()
    assert not checked.problems
    assert set(checked.names) == {"coding", "chat", "coder", "small"}
    coding = checked.names["coding"]
    assert (coding.alias, coding.engine) == ("coder", "llama")
    assert coding.model == Path(files.path("coder.gguf"))
    assert coding.profile == EffectiveProfile(
        task="chat",
        context_length=4096,
        parallel=1,
        drafting=False,
        draft=None,
        gpu_layers=None,
        idle_unload_s=900,
        keep_loaded="no",
        memory_gb=None,
    )
    assert (coding.size.size, coding.size.stated) == (1_500_000, False)
    chat = checked.names["chat"]
    assert (chat.engine, chat.profile.context_length) == ("omlx", None)
    assert chat.size.size == 600_000


def test_whether_parallel_is_a_load_setting_is_up_to_the_engine_type(files: Files) -> None:
    class LimitedByBerth(LlamaServerEngine):
        parallel_is_load_setting = False

    workload(files, parallel=2)
    checked = files.check()
    names, engine = checked.names, dict(checked.config.engines["llama"])
    for kind, share in ((LlamaServerEngine, False), (LimitedByBerth, True)):
        keys = [
            names[name].load_key(kind.model_construct(**engine)) for name in ("coder", "coding")
        ]
        assert (keys[0] == keys[1]) is share


def test_engine_choice_order(files: Files) -> None:
    files.second_engine("by-model")
    files.second_engine("by-workload", ports="9300-9319")
    assert files.check().names["coding"].engine == "llama"
    files.store["model_defaults"]["coder"] = {"engine": "by-model"}
    assert files.check().names["coding"].engine == "by-model"
    files.store["workloads"]["coding"]["engine"] = "by-workload"
    names = files.check().names
    assert names["coding"].engine == "by-workload"
    assert names["coder"].engine == "by-model"


def test_settings_come_from_the_workload_then_the_model_then_the_host(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {
        "profile": {"context_length": 8192, "parallel": 2, "resident": True}
    }
    workload(files, parallel=4, resident=False, gpu_layers="all", task="embeddings")
    names = files.check().names
    coding, coder = names["coding"].profile, names["coder"].profile
    assert (coding.context_length, coding.parallel, coding.idle_unload_s) == (8192, 4, 900)
    assert (coding.resident, coding.gpu_layers, coding.task) == (False, "all", "embeddings")
    assert (coder.parallel, coder.resident, coder.gpu_layers) == (2, True, None)


def test_each_option_comes_from_the_workload_then_the_model(files: Files) -> None:
    inherited = {"threads": 4, "swa-full": True, "no-warmup": True, "temp": 1}
    files.store["model_defaults"]["coder"] = {"profile": {"options": inherited}}
    workload(files, options={"threads": 8, "no-warmup": False, "seed": -1})
    names = files.check().names
    assert names["coder"].profile.options == (
        *(("no-warmup", True), ("swa-full", True)),
        *(("temp", 1), ("threads", 4)),
    )
    assert names["coding"].profile.options == (
        *(("no-warmup", False), ("seed", -1), ("swa-full", True)),
        *(("temp", 1), ("threads", 8)),
    )
    workload(files, options={})  # as if it was left out
    checked = files.check()
    names, engine = checked.names, checked.config.engines["llama"]
    assert names["coding"].load_key(engine) == names["coder"].load_key(engine)


def test_one_number_written_two_ways_is_one_load(files: Files) -> None:
    keys = []
    for value in (1, 1.0):
        workload(files, options={"temp": value})
        checked = files.check()
        keys.append(checked.names["coding"].load_key(checked.config.engines["llama"]))
    assert keys[0] == keys[1]


def test_options_an_engine_is_not_given(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"options": {"host": "192.0.2.1"}}}
    workload(files, options={"tools": "all", "cache-ram": -1, "threads": 4})
    said = reasons(files.check())
    assert "options.host (default of model coder): is not allowed: it would let others" in said
    assert "options.tools (workload coding): is not allowed: it lets a model run commands" in said
    assert "options.cache-ram (workload coding): must be a whole number, 0 or more" in said
    assert "threads" not in said and "192.0.2.1" not in said

    files.store["model_defaults"]["coder"] = {"profile": {"options": {"threads": 4}}}
    workload(files, options={"threads": False})  # leaves the inherited one out
    assert "coding" in files.check().names
    files.host["engines"]["llama"]["settings"].remove("options")
    said = reasons(files.check())
    assert "does not allow the setting options (workload coding)" in said


def test_a_profiles_own_prompt_cache_counts(files: Files) -> None:
    files.host["memory"]["budget_gb"] = 1
    engine = files.host["engines"]["llama"]
    engine["options"] = {"cache-ram": 100}
    workload(files, options={"cache-ram": 10})
    names = files.check().names
    assert names["coder"].size.size == 1_500_000 + 104_857_600
    assert names["coding"].size.size == 1_500_000 + 10_485_760


# --- Names that cannot be served: reported, and the others still resolve ---


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"alias": "gone"}, "there is no registered model with the alias gone"),
        ({"engine": "gone"}, "there is no engine gone that can be used"),
        ({"engine": "omlx"}, "engine omlx does not serve gguf"),
        (
            {"profile": {"context_length": 32769}},
            "context_length 32769 (workload coding) is above the maximum of 32768",
        ),
        ({"profile": {"memory_gb": 0.0009}}, "is below the size of the files, 0.001 GB"),
        ({"profile": {"drafting": True}}, "drafting is on and the model has no draft"),
    ],
)
def test_workload_that_cannot_be_served(files: Files, change: dict, expected: str) -> None:
    files.store["workloads"]["coding"] |= change
    checked = files.check()
    assert "workloads.json: workloads.coding: " in reasons(checked)
    assert expected in reasons(checked)
    assert set(checked.names) == {"chat", "coder", "small"}


def test_setting_the_engine_does_not_allow(files: Files) -> None:
    files.host["engines"]["llama"]["settings"] = ["task"]
    files.store["model_defaults"]["coder"] = {"profile": {"draft": "x"}}
    workload(files, parallel=2)
    text = reasons(files.check())
    assert "does not allow the setting parallel (workload coding)" in text
    assert "does not allow the setting draft (default of model coder)" in text


def test_no_engine_for_the_format(files: Files) -> None:
    del files.host["models"]["default_engine"]["gguf"]
    assert "the settings have no default engine for gguf" in reasons(files.check())


def test_workload_with_the_name_of_an_alias(files: Files) -> None:
    files.store["workloads"]["small"] = {"alias": "coder"}
    checked = files.check()
    assert "models.small: a workload has the same name" in reasons(checked)
    assert checked.names["small"].alias == "coder"


def test_default_for_an_unknown_model(files: Files) -> None:
    files.store["model_defaults"]["gone"] = {}
    checked = files.check()
    assert "model_defaults.gone: there is no registered model" in reasons(checked)
    assert len(checked.names) == 4


def test_engine_program_and_model_folder_that_are_not_there(files: Files) -> None:
    engine = files.host["engines"]["llama"]
    engine["program"] = "berth-no-such-program"
    files.host["models"]["folders"].append(str(files.root / "gone"))
    text = reasons(files.check())
    assert "engines.llama.program: its program was not found" in text
    assert "models.folders[1]: there is no folder" in text


# --- Drafts ---


def test_a_plain_profile_ignores_a_registered_draft(files: Files) -> None:
    files.add_draft("fast")
    coding = files.check().names["coding"]
    assert coding.draft is None
    assert coding.size.size == 1_500_000


def test_a_draft_that_is_missing_does_not_stop_a_plain_profile(files: Files) -> None:
    files.store["models"]["coder"]["drafts"] = {"fast": files.path("gone.gguf")}
    assert not files.check().problems
    workload(files, drafting=True)
    assert "drafts.fast: gone.gguf not found" in reasons(files.check())


def test_drafting_uses_the_named_draft_else_the_only_one(files: Files) -> None:
    files.add_draft("fast")
    workload(files, drafting=True)
    coding = files.check().names["coding"]
    assert coding.draft is not None and coding.draft.alias == "fast"
    assert coding.size.size == 1_800_000

    files.add_draft("fast", "faster")
    assert "has several drafts" in reasons(files.check())
    workload(files, drafting=True, draft="faster")
    assert files.check().names["coding"].draft.alias == "faster"
    workload(files, drafting=True, draft="gone")
    assert "the model has no draft gone" in reasons(files.check())


@pytest.mark.parametrize("task", ["embeddings", "rerank"])
def test_drafting_is_for_chat(files: Files, task: str) -> None:
    files.add_draft("fast")
    workload(files, drafting=True, task=task)
    assert f"drafting is for chat, not for {task}" in reasons(files.check())


def test_memory_gb_covers_the_draft_and_has_no_overhead(files: Files) -> None:
    files.add_draft("fast")
    workload(files, drafting=True, memory_gb=0.0011)
    assert "memory_gb 0.0011 is below the size of the files, 0.0012 GB" in reasons(files.check())
    workload(files, drafting=True, memory_gb=0.0012)
    size = files.check().names["coding"].size
    assert (size.size, size.stated) == (1_200_000, True)


# --- Memory ---


def test_overhead_gb_is_added_once_for_each_load(files: Files) -> None:
    files.add_file("eyes.gguf", 300_001)
    files.add_draft("fast")
    files.store["models"]["coder"]["files"]["projector"] = files.path("eyes.gguf")
    workload(files, drafting=True)
    engines = files.host["engines"]

    def sizes() -> list[int]:
        names = files.check().names
        assert not any(resolved.size.stated for resolved in names.values())
        return [names[name].size.size for name in ("coder", "coding", "chat")]

    without = [1_950_002, 2_250_002, 600_000]  # rounded up from 1_950_001.5 and 2_250_001.5
    assert sizes() == without
    engines["llama"]["overhead_gb"] = 0
    assert sizes() == without
    engines["llama"]["overhead_gb"] = 0.0007
    assert sizes() == [2_650_002, 2_950_002, 600_000]  # nothing for the other engine
    engines["omlx"]["overhead_gb"] = 0.001
    assert sizes() == [2_650_002, 2_950_002, 1_600_000]


def test_the_prompt_cache_counts_for_each_chat_load_of_llama_server(files: Files) -> None:
    files.host["memory"]["budget_gb"] = 1
    engine = files.host["engines"]["llama"]
    engine["options"] = {"cache-ram": 100}
    workload(files, parallel=3)  # a load of its own, with one cache whatever is in parallel
    names = files.check().names
    assert names["coder"].size.size == names["coding"].size.size == 1_500_000 + 104_857_600
    assert names["chat"].size.size == 600_000  # on oMLX

    workload(files, task="embeddings")
    assert files.check().names["coding"].size.size == 1_500_000
    workload(files, memory_gb=0.05)  # the whole load, as the operator states it
    assert files.check().names["coding"].size.size == 50_000_000


def test_nothing_is_added_to_memory_gb(files: Files) -> None:
    files.host["engines"]["llama"]["overhead_gb"] = 0.002
    workload(files, memory_gb=0.001)
    size = files.check().names["coding"].size
    assert (size.size, size.stated) == (1_000_000, True)
    workload(files, memory_gb=0.0009)  # it would be enough with the 0.002 GB
    assert "memory_gb 0.0009 is below the size of the files, 0.001 GB" in reasons(files.check())


def test_a_load_that_fits_only_without_overhead_gb(files: Files) -> None:
    engine = files.host["engines"]["llama"]
    engine["overhead_gb"] = 0.0045  # with the 0.0015 GB, all of the 0.006 GB beside the pool
    assert "coding" in files.check().names
    engine["overhead_gb"] = 0.0046
    checked = files.check()
    reason = "shared by coder, coding, needs 0.0061 GB and the resident models leave 0.006 GB"
    assert reasons(checked).count(reason) == 2
    assert set(checked.names) == {"chat", "small"}


def test_resident_models_that_fit_only_without_overhead_gb(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"resident": True}}
    workload(files, context_length=8192)
    engine = files.host["engines"]["llama"]
    engine["overhead_gb"] = 0.0015  # two loads of 0.003 GB
    assert not files.check().problems
    engine["overhead_gb"] = 0.0016
    assert "the resident models need 0.0062 GB together and there is 0.006 GB" in fatal(files)


def test_resident_models_that_do_not_fit_the_budget(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"resident": True, "memory_gb": 0.004}}
    assert not files.check().problems  # one load, shared by the workload and the alias
    workload(files, context_length=8192)
    text = fatal(files)
    assert "memory budget: the resident models need 0.008 GB together" in text
    assert "there is 0.006 GB" in text
    assert "coder 0.004 GB" in text and "coding 0.004 GB" in text


def test_resident_models_that_do_not_fit_their_pool(files: Files) -> None:
    files.store["model_defaults"]["small"] = {"profile": {"resident": True, "memory_gb": 0.005}}
    assert "memory pool of engine omlx: the resident models need 0.005 GB" in fatal(files)


def test_a_model_that_does_not_fit_beside_the_resident_ones(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"memory_gb": 0.004}}
    workload(files, resident=True, memory_gb=0.003, context_length=8192)
    checked = files.check()
    assert "models.coder: needs 0.004 GB and the resident models leave 0.003" in reasons(checked)
    assert "coding" in checked.names


def test_a_load_that_never_fits_is_refused_for_every_name_that_shares_it(files: Files) -> None:
    workload(files, memory_gb=0.007)
    checked = files.check()
    reason = "its load, shared by coder, coding, needs 0.007 GB and the resident models leave 0.006"
    assert reasons(checked).count(reason) == 2
    assert set(checked.names) == {"chat", "small"}


def test_a_shared_load_counts_the_highest_stated_size(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"resident": True}}
    workload(files, memory_gb=0.007)
    text = fatal(files)
    assert "need 0.007 GB together" in text
    assert "coder/coding" in text


def test_a_resident_load_keeps_out_the_models_other_load_on_a_multi_model_engine(
    files: Files,
) -> None:
    files.store["workloads"]["chat"]["profile"] = {"resident": True, "parallel": 4}
    assert not files.check().problems  # the parallel limit is Berth's own there
    files.store["workloads"]["embed"] = {"alias": "small", "profile": {"task": "embeddings"}}
    checked = files.check()
    assert "workloads.embed: its load settings differ from those of small/chat" in reasons(checked)
    assert "chat" in checked.names and "embed" not in checked.names


# --- The file's form ---


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ({"context_length": 0}, "context_length: input should be greater than or equal to 1"),
        ({"context_length": "8192"}, "context_length: input should be a valid integer"),
        ({"context_length": 8192.0}, "context_length: input should be a valid integer"),
        ({"parallel": 257}, "parallel: input should be less than or equal to 256"),
        ({"parallel": True}, "parallel: input should be a valid integer"),
        ({"drafting": "yes"}, "drafting: input should be a valid boolean"),
        ({"gpu_layers": -1}, "gpu_layers: must be a whole number, 0 or more"),
        ({"gpu_layers": "99 --host 0.0.0.0"}, "gpu_layers: must be a whole number, 0 or more"),
        ({"idle_unload_s": 0}, "idle_unload_s: input should be greater than or equal to 1"),
        ({"memory_gb": 0}, "memory_gb: input should be greater than 0"),
        (
            {"task": "translate"},
            "task: input should be 'chat', 'embeddings', 'rerank', 'images', 'video', 'speech' or "
            "'transcription'",
        ),
        ({"args": "--host 0.0.0.0"}, "args: is not a known setting"),
        ({"options": ["--threads"]}, "options: must be a group of options"),
        *[
            ({"options": {name: 1}}, "options: a name must be that of a long option")
            for name in ("--threads", "-t", "cache_ram", "a b", "a=b", "A", "", "a\n", "a" * 65)
        ],
        *[
            ({"options": {"mlock": value}}, "options: mlock: may not start with -")
            for value in ("--tools", "-ag", "-", "--")
        ],
        *[
            ({"options": {"mlock": value}}, "options: mlock: must be text")
            for value in (None, [1], {"a": 1}, "a\0b", "a" * 8193, 10**400, -(10**18))
        ],
    ],
)
def test_invalid_profile(files: Files, profile: dict, expected: str) -> None:
    workload(files, **profile)
    assert f"workloads.json: workloads.coding.profile.{expected}" in fatal(files)


def test_missing_model_role(files: Files) -> None:
    files.store["models"]["coder"]["files"] = {"projector": files.path("coder.gguf")}
    assert "models.coder.files.model: is required" in fatal(files)


@pytest.mark.parametrize("name", ["-m", "a,b", "a b", "", "x\n", "a" * 129])
def test_names_that_could_be_read_as_something_else(files: Files, name: str) -> None:
    files.store["workloads"] = {name: {"alias": "coder"}}
    assert "workloads" in fatal(files)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"version": 1,}', "is not valid JSON at line 1"),
        ('{"version": 2}', "version: input should be 1"),
        ("{}", "version: is required"),
        ("[]", "must be a group of named settings"),
        ('{"version": 1, "models": {}, "models": {}}', 'has "models" twice'),
        ('{"version": NaN}', "has NaN, which is not a JSON number"),
    ],
)
def test_unusable_file(files: Files, text: str, expected: str) -> None:
    path = files.write()
    files.store_path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError) as stop:
        check(path)
    assert expected in str(stop.value)


def test_an_empty_file_is_an_empty_start_and_a_missing_one_is_not(files: Files) -> None:
    files.store = {"version": 1}
    checked = files.check()
    assert not checked.names and not checked.problems
    files.store_path.unlink()
    assert not check(files.config_path).problems  # a new Berth
    Entries(check(files.config_path), lambda *_: None).take_over()
    assert not check(files.config_path).problems
    files.store_path.unlink()
    with pytest.raises(ConfigError, match="workloads.json: not found in data_dir"):
        check(files.config_path)


def test_a_byte_order_mark_is_accepted(files: Files) -> None:
    path = files.write()
    files.store_path.write_text(json.dumps(files.store), encoding="utf-8-sig")
    assert not check(path).problems


# --- Model files ---


def test_paths_outside_the_model_folders(files: Files) -> None:
    outside = files.root / "outside.gguf"
    outside.write_bytes(b"\0")
    for path in (str(outside), files.path("../outside.gguf"), str(files.root / "gone.gguf")):
        files.store["models"]["coder"]["files"]["model"] = path
        assert "is outside the model folders" in reasons(files.check())


def outside_paths(files: Files) -> list[str]:
    """The last one names another computer, which following it would contact."""
    paths = [str(files.root / "outside.gguf"), files.path("../outside.gguf")]
    return paths + ([r"\\192.0.2.1\share\outside.gguf"] if sys.platform == "win32" else [])


@pytest.fixture
def followed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every path whose links are followed."""
    paths = []
    real = os.path.realpath

    def watch(path: str | Path, **more: bool) -> str:
        paths.append(str(path))
        assert "192.0.2" not in str(path), "would contact another computer"
        return real(path, **more)

    monkeypatch.setattr(os.path, "realpath", watch)
    return paths


def test_a_path_outside_is_refused_without_following_it(files: Files, followed: list[str]) -> None:
    files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    for path in outside_paths(files):
        files.store["models"]["coder"] = {
            "format": "gguf",
            "files": {"model": path, "projector": path},
            "drafts": {"fast": path},
        }
        files.store["models"]["small"]["files"]["model"] = path.removesuffix(".gguf")
        text = reasons(files.check())
        for role in ("files.model", "files.projector", "drafts.fast"):
            assert f"{role}: outside.gguf is outside the model folders" in text
        assert "files.model: outside is outside the model folders" in text
    assert set(followed) == {str(files.models)}  # the host config's own


def test_a_model_folder_that_is_a_link(files: Files) -> None:
    shelf = files.root / "shelf"
    link(shelf, files.models)
    files.host["models"]["folders"] = [str(shelf)]
    folders = ModelFolders([shelf])
    for folder in (shelf, files.models):  # as the host config has it, and where it really is
        files.store["models"]["coder"]["files"]["model"] = str(folder / "coder.gguf")
        files.store["models"]["small"]["files"]["model"] = str(folder / "small-mlx")
        assert not files.check().problems
        found = [one.path for one in folders.contents(folder)]
        assert folder / "coder.gguf" in found


def link(path: Path, target: Path) -> None:
    """On Windows an ordinary account can link folders (as a junction) and often not files."""
    if sys.platform == "win32" and target.is_dir():
        import _winapi

        _winapi.CreateJunction(str(target), str(path))
        return
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("this account cannot create links")


def test_two_aliases_that_reach_the_same_files(files: Files) -> None:
    """A multi-model engine knows a model by its real folder, so a link makes no other model."""
    shelf = files.root / "shelf"
    link(shelf, files.models)
    files.host["models"]["folders"].append(str(shelf))
    files.store["models"]["again"] = {
        "format": "mlx",
        "files": {"model": str(shelf / "small-mlx")},
    }
    files.store["workloads"]["second"] = {"alias": "again"}
    checked = files.check()
    assert checked.names["again"].model == shelf / "small-mlx"  # the engine gets it as registered
    assert switching(checked) == {"chat": ["second"], "second": ["chat"]}

    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    assert "its alias differs from that of" in " ".join(files.check().rejected["second"])


def test_a_model_is_known_by_its_real_name(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    """As on macOS, which takes `SMALL-mlx` for `small-mlx` and keeps the spelling it was given."""
    if not (files.models / "SMALL-mlx").exists():
        pytest.skip("this file system tells upper and lower case apart")
    monkeypatch.setattr(os.path, "realpath", os.path.normpath)
    files.store["models"]["small"]["files"]["model"] = files.path("SMALL-mlx")
    small = files.check().names["small"]
    assert (small.model.name, small.real_model.name) == ("SMALL-mlx", "small-mlx")


def test_a_linked_folder(files: Files) -> None:
    outside = files.root / "outside"
    outside.mkdir()
    (outside / "a.gguf").write_bytes(b"\0")
    link(files.models / "linked", outside)
    files.store["models"]["coder"]["files"]["model"] = files.path("linked/a.gguf")
    assert "a.gguf is outside the model folders" in reasons(files.check())

    link(files.models / "small-mlx" / "extra", outside)
    assert "extra is a link to a folder" in reasons(files.check())


def test_a_link_out_of_the_model_folders(files: Files) -> None:
    outside = files.root / "outside.gguf"
    outside.write_bytes(b"\0")
    link(files.models / "linked.gguf", outside)
    files.store["models"]["coder"]["files"]["model"] = files.path("linked.gguf")
    assert "linked.gguf is outside the model folders" in reasons(files.check())


def test_a_link_inside_keeps_the_registered_path(files: Files) -> None:
    link(files.models / "linked.gguf", files.models / "coder.gguf")
    files.store["models"]["coder"]["files"]["model"] = files.path("linked.gguf")
    coding = files.check().names["coding"]
    assert coding.model.name == "linked.gguf"
    assert coding.size.size == 1_500_000


def test_a_split_model_counts_every_shard(files: Files) -> None:
    for number in (1, 2, 3):
        files.add_file(f"big-{number:05}-of-00003.gguf", 100_000)
    model = files.store["models"]["coder"]["files"]
    model["model"] = files.path("big-00001-of-00003.gguf")
    assert files.check().names["coding"].size.size == 450_000
    model["model"] = files.path("big-00002-of-00003.gguf")
    assert "is not the first shard" in reasons(files.check())
    model["model"] = files.path("big-00001-of-00003.gguf")
    os.remove(files.path("big-00003-of-00003.gguf"))
    assert "big-00003-of-00003.gguf not found" in reasons(files.check())


def test_a_projector_is_counted_and_a_file_in_two_roles_counts_once(files: Files) -> None:
    roles = files.store["models"]["coder"]["files"]
    roles["projector"] = files.path("draft.gguf")
    assert files.check().names["coding"].size.size == 1_800_000
    files.add_draft("fast")
    workload(files, drafting=True)
    assert files.check().names["coding"].size.size == 1_800_000


@pytest.mark.parametrize(
    ("path", "model_format", "expected"),
    [
        ("gone.gguf", "gguf", "gone.gguf not found"),
        ("small-mlx", "gguf", "is not a .gguf file"),
        ("coder.gguf", "mlx", "is not a folder"),
        ("gone", "mlx", "gone not found"),
        ("empty", "mlx", "has no config.json"),
        ("folder.gguf", "gguf", "folder.gguf is not a file"),
    ],
)
def test_files_that_do_not_match_the_format(
    files: Files, path: str, model_format: str, expected: str
) -> None:
    (files.models / "empty").mkdir()
    (files.models / "folder.gguf").mkdir()
    with pytest.raises(FileProblem, match=expected):
        ModelFolders([files.models]).measure(files.models / path, model_format)


def test_only_its_own_files_are_opened(files: Files) -> None:
    path = files.write()
    opened = []

    def record(event: str, arguments: tuple) -> None:
        if recording and event == "open" and str(arguments[0]).startswith(str(files.root)):
            opened.append(Path(arguments[0]).name)

    recording = True
    sys.addaudithook(record)  # sees every way Python opens a file; it cannot be removed
    checked = check(path)
    recording = False
    assert not checked.problems
    assert opened == ["berth.yml", "settings.json", "keys.json", "workloads.json"]
