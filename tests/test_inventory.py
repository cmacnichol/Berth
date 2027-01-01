"""The catalog's list of models: which answers can be used, the copy on disk, and what each name
gets from it. Nothing here talks to a catalog."""

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_catalog import Artifact, FakeCatalog

from berth.cli import main
from berth.inventory import InventoryProblem, read_cache, read_inventory, write_cache
from berth.model_files import ModelFolders
from berth.resolve import resolve_file, switching

pytestmark = pytest.mark.usefixtures("no_child")

GONE = object()


def cached(files: Files, catalog: FakeCatalog) -> Any:
    files.cache_inventory(catalog)
    return files.check()


# --- Which answers can be used ---


def test_an_answer_is_read_and_what_is_new_in_it_is_ignored(catalog: FakeCatalog) -> None:
    catalog.put("vision", "vision.gguf", needs=[("mmproj", "eyes")], drafts=["quick"])
    catalog.put("eyes", "eyes.gguf", listed=False, bytes=5)
    catalog.put("quick", "quick.gguf", listed=False, on_tier=False)
    answer = catalog.inventory() | {"new": 1}
    answer["models"][0]["new"] = {"a": [1]}
    inventory = read_inventory(json.dumps(answer).encode())
    assert set(inventory.models) == {"coder", "small", "vision"}
    vision = inventory.models["vision"]
    assert vision.revision == "vision@" + "a" * 40
    assert vision.files["mmproj"] == catalog.root / "eyes.gguf"
    assert [(one.alias, one.role, one.bytes) for one in vision.dependencies] == [
        ("eyes", "mmproj", 5)
    ]
    quick = vision.draft("quick")
    assert quick is not None and quick.file is None and not quick.on_serving_tier


@pytest.mark.parametrize(
    ("place", "value", "expected"),
    [
        (["models"], GONE, "inventory: models: is required"),
        (["models"], {}, "models: input should be a valid list"),
        (["generated_at"], GONE, "generated_at: is required"),
        (["models", 0, "revision"], GONE, "models[0].revision: is required"),
        (["models", 0, "revision"], "", "models[0].revision: string should have at least 1"),
        (["models", 0, "alias"], "--model", "models[0].alias: string should match pattern"),
        (["models", 0, "alias"], "small", "lists the model small twice"),
        (["models", 0, "bytes"], "5", "models[0].bytes: input should be a valid integer"),
        (["models", 0, "bytes"], -1, "models[0].bytes: input should be greater than or equal"),
        (["models", 0, "engines"], GONE, "models[0].engines: is required"),
        (["models", 0, "suggested_engines"], None, "suggested_engines: input should be a valid"),
        (["models", 0, "incompatible_engines"], "omlx", "incompatible_engines: input should be a"),
        (["models", 0, "drafts"], None, "models[0].drafts: input should be a valid list"),
        (["models", 0, "on_serving_tier"], "yes", "on_serving_tier: input should be a valid"),
        (["models", 0, "files"], GONE, "files does not have every role"),
        (["models", 0, "files", "model"], "coder.gguf", "must be an absolute path on this host"),
        (["models", 0, "files", "model"], "/models/../x.gguf", "must be an absolute path"),
        (["models", 0, "files", "model"], "/a\nb.gguf", "files.model: must be a path"),
        (["models", 0, "files", "model"], None, "files.model: must be a path"),
    ],
)
def test_one_bad_entry_makes_all_of_it_bad(
    catalog: FakeCatalog, place: list[Any], value: Any, expected: str
) -> None:
    answer = catalog.inventory()
    *way, last = place
    at: Any = answer
    for step in way:
        at = at[step]
    if value is GONE:
        del at[last]
    else:
        at[last] = value
    with pytest.raises(InventoryProblem) as stop:
        read_inventory(json.dumps(answer).encode())
    assert expected in str(stop.value)
    assert str(catalog.root) not in str(stop.value)


@pytest.mark.parametrize(
    ("sent", "read"),
    [
        (131072, 131072),
        (1, 1),
        (None, None),
        (0, None),
        (-4096, None),
        (4096.0, None),
        ("4096", None),
        (True, None),
        (10**30, None),
        ([4096], None),
    ],
)
def test_a_models_context_length(
    catalog: FakeCatalog, tmp_path: Path, sent: object, read: int | None
) -> None:
    """What cannot be a length counts as not given, and the rest of the answer is used."""
    answer = catalog.inventory()
    answer["models"][0]["context_length"] = sent
    inventory = read_inventory(json.dumps(answer).encode())
    assert [one.context_length for one in inventory.models.values()] == [read, None]
    cache = tmp_path / "inventory.json"
    write_cache(cache, inventory)
    kept = read_cache(cache)
    assert kept is not None and kept.models == inventory.models


@pytest.mark.parametrize("data", [b"", b"[]", b"null", b"{", b"\xff", b'{"models": NaN}'])
def test_what_is_no_inventory(data: bytes) -> None:
    with pytest.raises(InventoryProblem):
        read_inventory(data)


def test_an_inventory_that_cannot_be_used_is_not_quoted(catalog: FakeCatalog) -> None:
    """Only the names of its form are repeated, and the roles that Berth knows."""
    private = "/srv/models/x.gguf"
    answer = catalog.inventory()
    answer["models"][0]["files"][private] = "x"
    with pytest.raises(InventoryProblem, match=r"models\[0\]\.files: ") as stop:
        read_inventory(json.dumps(answer).encode())
    assert private not in str(stop.value)
    for twice, expected in ((private, "has a name twice"), ("models", 'has "models" twice')):
        with pytest.raises(InventoryProblem, match=expected) as stop:
            read_inventory(f'{{"{twice}": [], "{twice}": []}}'.encode())
        assert private not in str(stop.value)


def test_where_an_alias_has_a_path(catalog: FakeCatalog) -> None:
    """As a model, as what one needs and as a draft, chosen or not."""
    coder = catalog.artifacts["coder"]
    for alias in ("eyes", "quick", "slow"):
        catalog.put(alias, f"{alias}.gguf", listed=False)
    catalog.artifacts["slow"].on_tier = False
    coder.needs, coder.drafts = [("mmproj", "eyes")], ["quick", "slow"]

    def with_a_path() -> set[str]:
        inventory = read_inventory(json.dumps(catalog.inventory()).encode())
        aliases = ("coder", "eyes", "quick", "slow", "nobody")
        return {each for alias in aliases for each in inventory.revisions_with_a_path(alias)}

    assert with_a_path() == {coder.revision, *(f"{one}@{'a' * 40}" for one in ("eyes", "quick"))}
    coder.on_tier = False
    assert with_a_path() == {f"quick@{'a' * 40}"}


def test_a_path_on_another_computer_is_refused(catalog: FakeCatalog) -> None:
    answer = catalog.inventory()
    answer["models"][0]["files"]["model"] = "//server/share/coder.gguf"
    text = json.dumps(answer).encode()
    if Path("//server/share").drive:  # on Windows that is a computer, elsewhere a folder
        with pytest.raises(InventoryProblem, match="on this host"):
            read_inventory(text)


# --- The copy on disk ---


def test_the_copy_on_disk_is_the_same_and_is_replaced_whole(
    catalog: FakeCatalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog.put("quick", "quick.gguf", listed=False, on_tier=False)
    catalog.artifacts["coder"].drafts.append("quick")
    first = read_inventory(json.dumps(catalog.inventory()).encode())
    path = tmp_path / "cache.json"
    assert read_cache(path) is None
    write_cache(path, first)
    assert read_cache(path) == first

    catalog.artifacts["coder"].commit = "b" * 40
    second = read_inventory(json.dumps(catalog.inventory()).encode())

    def crash(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("os.replace", crash)
        with pytest.raises(KeyboardInterrupt):
            write_cache(path, second)
    assert read_cache(path) == first
    write_cache(path, second)
    assert read_cache(path) == second


def test_berth_starts_without_and_with_a_copy_that_cannot_be_used(
    files: Files, catalog: FakeCatalog
) -> None:
    checked = files.check()
    assert checked.names == {}
    assert set(checked.rejected) == {"coding", "chat"}
    assert "inventory.json: there is no inventory yet" in reasons(checked)
    assert "coding: the catalog has not given Berth its models yet" in reasons(checked)
    files.cache.write_text('{"models": [')
    assert "the last inventory cannot be used: inventory: is not valid JSON" in reasons(
        files.check()
    )


def test_the_check_command_with_the_catalog(
    files: Files, catalog: FakeCatalog, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog.put("odd", "odd", format="pytorch", engines=[])
    files.cache_inventory(catalog)
    assert main(["check", "--config", str(files.write())]) == 0
    output = capsys.readouterr()
    assert output.err == ""  # a model that nobody asks for is no mistake
    assert (
        "note: catalog: models.odd: it is a pytorch model, which Berth cannot serve" in output.out
    )
    assert "coding: coder, llama, chat, context 4096, parallel 1, 0.0015 GB est" in output.out
    files.store["workloads"]["coding"]["alias"] = "odd"
    assert main(["check", "--config", str(files.write())]) == 1


# --- What a name gets ---


def test_names_resolve_without_a_look_at_any_model_file(
    files: Files, catalog: FakeCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    def look(*_: object) -> None:
        raise AssertionError("looked at a model file")

    monkeypatch.setattr(ModelFolders, "measure", look)
    monkeypatch.setattr(ModelFolders, "contents", look)
    catalog.root = Path(files.path("not-there"))
    checked = cached(files, catalog)
    assert not checked.problems and not checked.notes
    assert set(checked.names) == {"coding", "chat", "coder", "small"}
    coding = checked.names["coding"]
    assert coding.model == coding.real_model == catalog.root / "coder.gguf"
    assert coding.revisions == {"model": "coder@" + "a" * 40}
    assert (coding.size.size, coding.size.stated) == (1_500_000, False)
    assert checked.names["chat"].engine == "omlx"
    assert checked.names["chat"].size.size == 600_000


def test_the_size_is_that_of_every_part_the_load_uses(files: Files, catalog: FakeCatalog) -> None:
    catalog.put("eyes", "eyes.gguf", listed=False, bytes=300_000)
    catalog.put("quick", "quick.gguf", listed=False, bytes=200_000)
    catalog.artifacts["coder"].needs.append(("mmproj", "eyes"))
    catalog.artifacts["coder"].drafts.append("quick")
    plain = cached(files, catalog).names["coding"]
    assert plain.size.size == 1_300_000 * 1.5
    assert plain.needed_files == {"mmproj": catalog.root / "eyes.gguf"}
    assert plain.dependencies == {"mmproj": "eyes"}
    assert set(plain.revisions) == {"model", "mmproj"}

    files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    drafted = cached(files, catalog).names["coding"]
    assert drafted.size.size == 1_500_000 * 1.5
    assert drafted.draft is not None
    assert (drafted.draft.alias, drafted.draft.path) == ("quick", catalog.root / "quick.gguf")
    assert set(drafted.revisions) == {"model", "mmproj", "draft"}

    files.host["engines"]["llama"]["overhead_gb"] = 0.001  # once, not for each part
    assert cached(files, catalog).names["coding"].size.size == 1_500_000 * 1.5 + 1_000_000

    engine = files.host["engines"]["llama"]
    engine["options"] = {"cache-ram": 1}
    size = cached(files, catalog).names["coding"].size.size
    assert size == 1_500_000 * 1.5 + 1_000_000 + 1_048_576


def test_a_model_of_unknown_size_needs_a_stated_one(files: Files, catalog: FakeCatalog) -> None:
    catalog.artifacts["coder"].bytes = 0
    assert "coding: the catalog does not know the size of coder" in reasons(cached(files, catalog))
    files.store["workloads"]["coding"]["profile"] = {"memory_gb": 0.003}
    files.host["engines"]["llama"]["overhead_gb"] = 0.001  # nothing is added to memory_gb
    checked = cached(files, catalog)
    assert checked.names["coding"].size.size == 3_000_000


def test_paths_are_used_only_when_every_role_has_one(files: Files, catalog: FakeCatalog) -> None:
    catalog.put("quick", "quick.gguf", listed=False, on_tier=False)
    catalog.artifacts["coder"].drafts.append("quick")
    files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    names = cached(files, catalog).names
    assert not names["coding"].has_files
    assert names["coder"].has_files  # the plain one does not wait for a draft
    catalog.artifacts["quick"].on_tier = True
    assert cached(files, catalog).names["coding"].has_files
    catalog.artifacts["quick"].path = "quick.safetensors"
    assert not cached(files, catalog).names["coding"].has_files


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"format": "safetensors"}, "it is a safetensors model, which Berth cannot serve"),
        (
            {"needs": [("adapter", "part")]},
            "it needs part as its adapter, which Berth cannot give an",
        ),
        ({"format": "mlx", "needs": [("mmproj", "part")]}, "only a gguf model has a separate"),
        ({"format": "mlx", "table": ("t.gguf", 1)}, "has a separate per-layer embedding table"),
        ({"needs": [("ple", "part")], "table": ("t.gguf", 1)}, "lists more than one per-layer"),
        ({"needs": [("draft", "part")]}, "it needs part as its draft, which Berth cannot give an"),
        ({"bytes": 20_000_000}, "needs 0.03 GB and the resident models leave"),
    ],
)
def test_a_model_that_cannot_be_served(
    files: Files, catalog: FakeCatalog, change: dict[str, Any], expected: str
) -> None:
    catalog.put("part", "part.gguf", listed=False)
    for name, value in change.items():
        setattr(catalog.artifacts["coder"], name, value)
    checked = cached(files, catalog)
    assert expected in " ".join(checked.rejected["coding"])
    assert expected in " ".join(checked.reasons("models", "coder"))
    assert [str(one) for one in checked.problems if "models.coder" in str(one)] == []
    assert "chat" in checked.names


# --- A file of its own for the per-layer embedding table ---


def test_a_split_build(files: Files, catalog: FakeCatalog) -> None:
    """The table is in the model's own files, so it has the model's alias and revision."""
    coder = catalog.artifacts["coder"]
    catalog.put("eyes", "eyes.gguf", listed=False, bytes=300_000)
    coder.needs = [("mmproj", "eyes")]
    coder.table = ("ngram/table-00002-of-00002.gguf", 2_000_000)  # one file, whatever its name says
    coding = cached(files, catalog).names["coding"]
    assert coding.has_files
    assert coding.needed_files == {
        "mmproj": catalog.root / "eyes.gguf",
        "ple": catalog.root / "ngram/table-00002-of-00002.gguf",
    }
    assert coding.aliases == {"model": "coder", "mmproj": "eyes", "ple": "coder"}
    assert coding.revisions["ple"] == coding.revisions["model"]
    assert coding.size.size == 3_300_000 * 1.5

    coder.on_tier = False
    coding = cached(files, catalog).names["coding"]
    assert not coding.has_files and coding.needed_files == {}

    # Below the size of all files, the table's included.
    files.store["workloads"]["coding"]["profile"] = {"memory_gb": 0.002}
    assert "memory_gb 0.002 is below the size of the files" in reasons(cached(files, catalog))


@pytest.mark.parametrize("path", ["table.safetensors", "ngram"])
def test_a_table_that_is_no_gguf_file(files: Files, catalog: FakeCatalog, path: str) -> None:
    catalog.artifacts["coder"].table = (path, 1)
    assert not cached(files, catalog).names["coding"].has_files


# --- A codec ---


def add_audio(files: Files) -> None:
    files.host["engines"]["audio"] = {
        "type": "crispasr",
        "program": files.path("program"),
        "ports": "9300-9309",
        "formats": ["gguf"],
        "overhead_factor": 1,
        "settings": ["task", "options"],
    }
    files.store["workloads"]["coding"] = {
        "alias": "coder",
        "engine": "audio",
        "profile": {"task": "speech"},
    }


def test_a_codec_from_another_folder(files: Files, catalog: FakeCatalog) -> None:
    add_audio(files)
    catalog.put("tokenizer", "codecs/tokenizer.gguf", listed=False, bytes=300_000)
    catalog.artifacts["coder"].needs = [("codec", "tokenizer")]
    checked = cached(files, catalog)
    coding = checked.names["coding"]
    assert coding.needed_files == {"codec": catalog.root / "codecs/tokenizer.gguf"}
    assert coding.aliases == {"model": "coder", "codec": "tokenizer"}
    assert coding.size.size == 1_300_000
    [reason] = [one.reason for one in checked.notes if "codec" in one.reason]
    assert "which Berth can give to crispasr only; engine llama is" in reason


def test_a_model_of_the_catalog_that_is_known_to_need_a_codec(
    files: Files, catalog: FakeCatalog
) -> None:
    add_audio(files)
    catalog.put("talker", "Qwen3-TTS-0.6B.gguf")  # its alias says nothing
    catalog.put("orpheus", "talker.gguf", on_tier=False)
    for alias in ("talker", "orpheus"):
        files.store["workloads"]["coding"]["alias"] = alias
        [reason] = cached(files, catalog).rejected["coding"]
        assert reason.endswith(
            "needs its codec, which is a file of its own; link it to the model in the catalog"
        )


@pytest.mark.parametrize("engine", ["splash", "crispasr", "omlx"])
def test_only_llama_server_is_given_a_table(
    files: Files, catalog: FakeCatalog, engine: str
) -> None:
    catalog.artifacts["coder"].table = ("table.gguf", 1)
    workload = files.store["workloads"]["coding"] = {"alias": "coder", "engine": engine}
    if engine == "crispasr":
        workload["profile"] = {"task": "speech"}
    if engine == "omlx":
        files.host["engines"]["omlx"]["formats"] = ["mlx", "gguf"]
    else:
        files.host["engines"][engine] = {
            "type": engine,
            "program": files.path("program"),
            "ports": "9300-9309",
            "formats": ["gguf"],
            "overhead_factor": 1.2,
            "settings": ["task", "context_length"] if engine == "splash" else ["task"],
        } | ({"context_length": {"default": 4096, "max": 32768}} if engine == "splash" else {})
    checked = cached(files, catalog)
    [reason] = checked.rejected["coding"]
    assert reason == (
        "it needs its per-layer embedding table as a file of its own, which Berth can give to "
        f"llama-server only; engine {engine} is of type {engine}"
    )
    assert "coder" in checked.names  # on the host's default engine


# --- Drafts ---


def with_drafts(catalog: FakeCatalog, **drafts: list[str]) -> Artifact:
    for alias, engines in drafts.items():
        catalog.put(alias, f"{alias}.gguf", listed=False, engines=engines)
        catalog.artifacts["coder"].drafts.append(alias)
    return catalog.artifacts["coder"]


def test_the_only_draft_that_works_with_the_engine(files: Files, catalog: FakeCatalog) -> None:
    files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    with_drafts(catalog, other=["omlx"], quick=["llama-server"])
    checked = cached(files, catalog)
    assert checked.names["coding"].draft.alias == "quick"

    with_drafts(catalog, unsure=[])  # it says no engine, so it may work
    assert "the model has several drafts; name one" in reasons(cached(files, catalog))
    files.store["workloads"]["coding"]["profile"]["draft"] = "other"  # the user knows better
    assert cached(files, catalog).names["coding"].draft.alias == "other"

    del files.store["workloads"]["coding"]["profile"]["draft"]
    catalog.artifacts["coder"].drafts = ["other"]
    assert "the model has no draft for this engine" in reasons(cached(files, catalog))
    catalog.artifacts["coder"].drafts = []
    assert "coding: drafting is on and the model has no draft" in reasons(cached(files, catalog))


@pytest.mark.parametrize("engines", [[], ["llama-server"]])
def test_a_draft_that_the_user_ruled_out_for_the_engine_is_only_used_by_name(
    files: Files, catalog: FakeCatalog, engines: list[str]
) -> None:
    profile = files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    with_drafts(catalog, quick=engines)
    quick = catalog.artifacts["quick"]
    for ruled_out in (None, [], ["omlx"]):  # another type says nothing about this engine
        quick.ruled_out = ruled_out
        assert cached(files, catalog).names["coding"].draft.alias == "quick"
    quick.ruled_out = ["omlx", "llama-server"]
    [reason] = cached(files, catalog).rejected["coding"]
    assert reason == "drafting is on and the model has no draft for this engine"
    profile["draft"] = "quick"
    assert cached(files, catalog).names["coding"].draft.alias == "quick"

    del profile["draft"]
    with_drafts(catalog, other=engines)
    assert cached(files, catalog).names["coding"].draft.alias == "other"
    profile["draft"] = "quick"
    assert cached(files, catalog).names["coding"].draft.alias == "quick"


def test_a_draft_bundled_with_its_model(files: Files, catalog: FakeCatalog) -> None:
    """ModelHarbor lists it under the model's own alias and revision, with a folder of its own."""
    files.host["engines"]["omlx"]["settings"].append("drafting")
    files.store["workloads"]["chat"]["profile"] = {"drafting": True}
    answer = catalog.inventory()
    small = answer["models"][1]
    small["drafts"] = [
        {
            "alias": "small",
            "revision": small["revision"],
            "engines": ["omlx"],
            "bytes": 100_000,
            "on_serving_tier": True,
            "file": files.path("small-mlx-mtp"),
        }
    ]
    files.cache.write_text(json.dumps(answer))
    chat = files.check().names["chat"]
    assert chat.draft.alias == "small"
    assert chat.draft.path == Path(files.path("small-mlx-mtp"))
    assert chat.revisions["draft"] == chat.revisions["model"]
    assert chat.size.size == 720_000

    # It has its model's types, so where the user names a ruled-out engine, it has to be named too.
    small["engines"] = small["drafts"][0]["engines"] = []
    small["incompatible_engines"] = small["drafts"][0]["incompatible_engines"] = ["omlx"]
    files.cache.write_text(json.dumps(answer))
    assert "its type omlx is set to Denied" in files.check().rejected["chat"][0]
    files.store["workloads"]["chat"]["engine"] = "omlx"
    assert "the model has no draft for this engine" in files.check().rejected["chat"][0]
    files.store["workloads"]["chat"]["profile"]["draft"] = "small"
    assert files.check().names["chat"].draft.alias == "small"


# --- Another source ---


def test_changing_the_source_keeps_every_entry(files: Files, catalog: FakeCatalog) -> None:
    """Matched by alias: what the catalog does not have is unavailable, and comes back when the
    source is changed back."""
    local = {
        "coder": {"format": "gguf", "files": {"model": files.path("coder.gguf")}},
        "mine": {"format": "gguf", "files": {"model": files.path("draft.gguf")}},
    }
    files.store["models"] = local
    files.store["workloads"] = {"coding": {"alias": "coder"}, "own": {"alias": "mine"}}
    files.store["model_defaults"] = {"mine": {"profile": {"parallel": 2}}}
    checked = cached(files, catalog)
    assert set(checked.file.workloads) == {"coding", "own"}
    assert set(checked.file.models) == {"coder", "mine"}
    assert checked.rejected == {"own": ["the catalog lists no model with the alias mine"]}
    assert checked.reasons("model_defaults", "mine")
    assert checked.names["coding"].revisions

    catalog_only = files.host["models"]
    files.host["models"] = catalog_only | {"source": "local", "folders": [str(files.models)]}
    back = files.check()
    assert not back.problems
    assert back.names["own"].profile.parallel == 2
    assert back.names["coding"].revisions == {}


def test_a_workload_hides_a_model_that_gets_its_name(files: Files, catalog: FakeCatalog) -> None:
    catalog.put("coding", "coding.gguf")
    checked = cached(files, catalog)
    assert checked.names["coding"].alias == "coder"
    assert not checked.problems
    assert "a workload has the same name" in checked.reasons("models", "coding")[0]


# --- A name that has a load, when the catalog changes ---


def test_a_name_with_a_load_is_kept_when_its_next_load_could_not_be_served(
    files: Files, catalog: FakeCatalog
) -> None:
    before = cached(files, catalog)
    keep = {name: before.names[name] for name in ("coding", "coder")}

    def after(**change: Any) -> Any:
        catalog.put("coder", "coder.gguf", **change)
        now = read_inventory(json.dumps(catalog.inventory()).encode())
        return resolve_file(before.config, "berth.yml", before.file, {}, now, keep)

    for change, expected in (
        ({"format": "pytorch"}, "pytorch"),
        ({"bytes": 20_000_000}, "needs 0.03 GB"),
    ):
        checked = after(**change)
        assert checked.kept == {"coding", "coder"}
        assert checked.rejected == {}
        assert expected in " ".join(checked.reasons("workloads", "coding"))
        kept = checked.names["coding"]
        assert kept.revisions == before.names["coding"].revisions
        assert not kept.has_files  # the catalog is asked before anything is loaded from them

    catalog.listed.remove("coder")
    now = read_inventory(json.dumps(catalog.inventory()).encode())
    checked = resolve_file(before.config, "berth.yml", before.file, {}, now, keep)
    assert checked.kept == {"coding", "coder"}
    without = resolve_file(before.config, "berth.yml", before.file, {}, now)
    assert set(without.rejected) == {"coding"}
    assert "coder" not in without.names


def test_workloads_that_switch_one_model_are_found_without_paths(
    files: Files, catalog: FakeCatalog
) -> None:
    files.host["engines"]["omlx"]["settings"].append("drafting")
    catalog.put("quick", "quick-mlx", listed=False, on_tier=False, engines=["omlx"], format="mlx")
    catalog.artifacts["small"].drafts.append("quick")
    files.store["workloads"]["fast"] = {"alias": "small", "profile": {"drafting": True}}
    assert switching(cached(files, catalog)) == {"chat": ["fast"], "fast": ["chat"]}


@pytest.mark.parametrize(
    ("sent", "read"),
    [(18_432, 18_432), (0, None), (-1, None), (1.5, None), ("9", None), (True, None), (1e9, None)]
    + [(10**9, None), (None, None), ([1], None)],
)
def test_the_memory_of_a_token(catalog: FakeCatalog, sent: object, read: int | None) -> None:
    """Of a model and of a draft. What cannot be one counts as not given."""
    catalog.put("quick", "quick.gguf", listed=False)
    catalog.artifacts["coder"].drafts = ["quick"]
    answer = catalog.inventory()
    one = next(model for model in answer["models"] if model["alias"] == "coder")
    one["context_bytes_per_token"] = one["drafts"][0]["context_bytes_per_token"] = sent
    model = read_inventory(json.dumps(answer).encode()).models[one["alias"]]
    assert model.context_bytes_per_token == read
    assert model.drafts[0].context_bytes_per_token == read
