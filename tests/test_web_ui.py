"""The web UI's files: who may get them, how, and that they keep to the management API.

How the page behaves in a browser is tried by hand (docs/smoke-test.md).
"""

import re
from pathlib import Path

import pytest
from conftest import Files
from fake_engine import FakeEngine
from serving import run_async
from test_front_door import OPERATOR, USER, Door, door, echo

import berth
from berth.loads import UNKNOWN, Phase
from berth.profile import EngineProfile
from berth.web_ui import pages

FOLDER = Path(berth.__file__).parent / "ui"
SOURCES = {file.name: file.read_text(encoding="utf-8") for file in FOLDER.iterdir()}
SCRIPTS = {name: text for name, text in SOURCES.items() if name.endswith(".js")}


async def get(berth: Door, path: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    url = f"http://127.0.0.1:{berth.port}{path}"
    async with berth.session.request(method, url) as answer:
        return answer.status, dict(answer.headers), await answer.read()


@run_async
async def test_a_browser_gets_the_page_without_a_key_and_with_strict_headers(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        served = set()
        for path in pages():
            status, headers, body = await get(berth, path)
            assert status == 200
            [name] = [name for name, text in SOURCES.items() if text.encode() == body]
            served.add(name)
            policy = dict(
                part.strip().split(" ", 1) for part in headers["Content-Security-Policy"].split(";")
            )
            assert policy["default-src"] == policy["frame-ancestors"] == "'none'"
            assert policy["form-action"] == policy["base-uri"] == "'none'"
            assert policy["script-src"] == policy["style-src"] == policy["connect-src"] == "'self'"
            assert policy["require-trusted-types-for"] == "'script'"
            assert headers["X-Frame-Options"] == "DENY"
            assert headers["X-Content-Type-Options"] == "nosniff"
            assert "Set-Cookie" not in headers
        assert served == set(SOURCES)  # none is forgotten
        assert (await get(berth, "/", "HEAD"))[0] == 200


@run_async
async def test_only_the_page_itself_is_open(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        for path in ("/ui", "/ui/", "/ui/other.js", "/ui/%2e%2e/serve.py", "/api/v1/entries"):
            assert (await get(berth, path))[0] == 401
        assert (await berth.call("POST", "/", headers={})).status == 401


@run_async
async def test_the_page_is_gone_when_the_ui_is_off(files: Files) -> None:
    files.host["ui"] = False
    async with door(files, FakeEngine(echo)) as berth:
        for path in pages():
            assert (await berth.call("GET", path, headers={})).status == 401
            assert (await berth.call("GET", path, headers=USER)).status == 404
        assert (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).status == 200


def test_every_file_the_page_names_is_served() -> None:
    named = re.findall(r'(?:src|href)="(/[^"]*)"', SOURCES["index.html"])
    named += [f"/ui/{name}" for text in SCRIPTS.values() for name in re.findall(r'"\./(.+)"', text)]
    assert len(named) > 8
    assert set(named) <= set(pages())


@pytest.mark.parametrize("name", SOURCES)
def test_nothing_comes_from_another_host(name: str) -> None:
    addresses = re.findall(r"https?://[^\s\"']+|url\(|@import|[\"'(]//", SOURCES[name])
    assert addresses == (["http://www.w3.org/2000/svg"] if name == "icon.svg" else [])


@pytest.mark.parametrize("name", SCRIPTS)
def test_scripts_make_no_html_and_keep_and_log_nothing(name: str) -> None:
    unwanted = (
        "innerHTML outerHTML insertAdjacentHTML document.write DOMParser srcdoc eval( Function( "
        "localStorage sessionStorage indexedDB document.cookie console."
    )
    assert [word for word in unwanted.split() if word in SCRIPTS[name]] == []


def test_the_page_asks_nothing_but_the_management_api() -> None:
    assert [name for name, text in SCRIPTS.items() if "fetch(" in text] == ["api.js"]
    assert SCRIPTS["api.js"].count("fetch(") == 1
    assert "fetch(ROOT + path" in SCRIPTS["api.js"]
    assert 'const ROOT = "/api/v1/";' in SCRIPTS["api.js"]


def test_a_name_that_every_object_has_is_not_taken_for_an_entry() -> None:
    """`constructor` is a valid name, and a plain object answers to it even when it is empty."""
    assert "JSON.parse(await answer.text(), bare)" in SCRIPTS["api.js"]
    assert "Object.assign(Object.create(null), value)" in SCRIPTS["api.js"]
    assert ".json()" not in SCRIPTS["api.js"]


def test_the_form_has_every_setting_of_an_engine_profile() -> None:
    _, _, settings = SCRIPTS["words.js"].partition("export const SETTINGS = {")
    names = re.findall(r"^  (\w+): \{", settings.partition("\n};")[0], re.MULTILINE)
    assert names == list(EngineProfile.model_fields)


def test_a_model_of_the_catalog_shows_what_the_user_ruled_out_for_it_and_its_drafts() -> None:
    _, _, page = SCRIPTS["entries.js"].partition("function catalogModelPage(")
    page = page.partition("\n}")[0]
    assert '` Set to Does not work there: ${one.incompatible_engines.join(", ")}.`' in page
    assert "drafts.map(draftInWords)" in page
    _, _, draft = SCRIPTS["entries.js"].partition("function draftInWords(")
    assert "draft.incompatible_engines" in draft.partition("\n}")[0]


def test_a_form_that_is_redrawn_keeps_the_list_that_has_the_focus() -> None:
    """A new list has forgotten the letters typed so far. Typing `small` then chose `markup`: each
    letter chooses an option, which draws the form again."""
    assert "const redraw = () => showFields(place, fields(redraw));" in SCRIPTS["entries.js"]
    assert "show(place" not in SCRIPTS["entries.js"]
    _, _, keeps = SCRIPTS["dom.js"].partition("export function showFields(")
    keeps = keeps.partition("\n}")[0]
    assert "if (child !== kept) child.remove()" in keeps
    assert "replaceChildren" not in keeps


@pytest.mark.parametrize(
    ("script", "start", "links"),
    [
        ("state.js", "export function statePage(", 2),
        ("entries.js", "export function workloadsPage(", 2),
        ("entries.js", "export function modelsPage(", 3),
        ("entries.js", "const heading = ", 1),
    ],
)
def test_links_on_a_page_that_refreshes_itself_keep_the_focus(
    script: str, start: str, links: int
) -> None:
    """`show` gives the focus back by `id`. Without one it went to the heading every 2 s."""
    drawn = part(script, start, "\n\n" if start.startswith("const") else "\n}\n")
    assert len(re.findall(r'h\(\s*"a",', drawn)) == links
    assert len(re.findall(r'h\(\s*"a",\s*\{\s*id: ', drawn)) == links


def test_a_page_that_would_look_the_same_is_not_drawn_again() -> None:
    draw = part("app.js", "function draw() {", "\n}\n")
    # After `open` it is drawn anew in any case: a form then has the newest version of its entry.
    assert '(shown ? refreshed : show)(at("main"), current.draw());\n  shown = from;' in draw
    assert 'shown = "";' in part("app.js", "function open() {", "\n}\n")
    assert "node.isEqualNode(now[i])" in part("dom.js", "export function refreshed(", "\n}\n")


def test_the_state_page_has_words_for_whatever_a_load_is_reported_as() -> None:
    _, _, phases = SCRIPTS["state.js"].partition("const PHASES = {")
    names = re.findall(r"^  (\w+): \"", phases.partition("\n};")[0], re.MULTILINE)
    assert sorted(names) == sorted([*Phase, UNKNOWN])


def test_the_state_page_says_why_a_load_is_unknown_and_lets_it_be_unloaded() -> None:
    page = SCRIPTS["state.js"]
    assert f'load.phase === "{UNKNOWN}" && h("p", {{ class: "attention" }}, cannotTell(' in page
    _, _, reason = page.partition("function cannotTell(")
    assert "${engine.waits_for}" in reason.partition("\n}")[0]
    assert f'["loaded", "{UNKNOWN}"].includes(load.phase)' in page
    assert f".hull.{UNKNOWN} " in SOURCES["app.css"]


def part(script: str, start: str, end: str) -> str:
    _, found, rest = SCRIPTS[script].partition(start)
    assert found, start
    return rest.partition(end)[0]


@pytest.mark.parametrize("page", ["workloadsPage", "modelsPage"])
def test_each_workload_and_model_has_a_load_button_beside_its_actions(page: str) -> None:
    listed = part("entries.js", f"export function {page}(", "\n}\n")
    beside = r'class: "actions" \},\s+loadButton\(context, (\w+), one, (`.-\$\{\1\}`)\),'
    [(name, link)] = re.findall(beside, listed)
    assert f"[{name}, one]" in listed
    assert f'h("a", {{ id: {link}, ' in listed  # where the focus goes when neither is left


def test_the_load_button_is_there_only_when_it_can_do_something() -> None:
    button = part("entries.js", "function loadButton(", "\n}\n")
    phase, _, rest = button.partition("if (!one.served || one.reasons.length || rejected[name])")
    assert rest.startswith(" return null;")
    assert "if (load) return" in phase and "PHASES[load.phase]" in phase
    assert '"aria-label": `Load ${name}`' in rest  # so a screen reader tells them apart
    # The page draws itself again every 2 s, and gives the focus back by this.
    assert 'const place = { id: `load-${name}`, "data-next": next };' in phase
    assert 'h("span", { ...place, ' in phase and 'h("button", { ...place, ' in rest


def test_the_page_says_what_came_of_a_load_and_offers_the_way_to_state() -> None:
    load = part("app.js", "async load(name) {", "\n  },\n")
    assert 'call("POST", "loads", { body: { model: name } })' in load
    assert "`The load of ${name} has begun.`" in load
    assert 'say(error.message, "bad", true)' in load
    says = part("app.js", "function say(", "\n}\n")
    assert 'ofLoad ? [" ", h("a", { href: "#/state" }' in says
    # The list is long, and the message is at the top of the page.
    assert 'ofLoad ? " in-view"' in says
    assert re.search(r"\.notice\.in-view \{ position: sticky;", SOURCES["app.css"])


LISTS = ["workloadsPage", "modelsPage"]


def test_the_search_box_stays_while_the_page_is_drawn_again() -> None:
    """A new one would lose the cursor, and what an input method has not finished, every 2 s."""
    form = part("entries.js", "function searchForm(", "\n}\n")
    assert '"data-keep": true' in form
    assert "isSet" not in form  # what comes and goes with the first letter is not in it
    draws = part("dom.js", "export function refreshed(", "\n}\n")
    kept = "node.dataset?.keep !== undefined && node.id === now[i].id"
    assert f"else if ({kept}) refreshed(now[i], ...node.childNodes);" in draws
    assert "replaceChildren" not in draws and "show(" not in draws
    assert "if (focused && !focused.isConnected) focusAgain(container, focused);" in draws


def test_the_number_of_results_is_told_to_a_screen_reader() -> None:
    said = part("entries.js", "function howMany(", "\n}\n")
    # Only a change inside an element that stays is told.
    assert re.search(r'h\(\s*"p",\s*\{[^}]*role: "status", "data-keep": true \}', said)
    assert '{ id: "found", class: "found", "data-keep": true }' in said
    # The focus goes to the search box when the button that has it is gone.
    assert 'type: "reset", form: "find", id: "find-clear", "data-next": "find-text"' in said


@pytest.mark.parametrize("page", LISTS)
def test_both_lists_can_be_searched_and_each_name_copied(page: str) -> None:
    listed = part("entries.js", f"export function {page}(", "\n}\n")
    kind = page.removesuffix("Page")
    assert f'searchOf(context, "{kind}")' in listed
    assert f'searchForm(context, "{kind}", ' in listed
    assert "found.map(([" in listed
    [(name, link)] = re.findall(r"copyButton\(context, (\w+), (`.-\$\{\1\}`)\)", listed)
    assert f'h("a", {{ id: {link}, ' in listed


def test_a_search_is_kept_until_the_user_signs_out() -> None:
    assert "entries: null, searches: {} });" in part("app.js", "const nothing = ", "const store")
    assert "store.searches[page] = " in part("app.js", "search(page, given) {", "\n  },\n")
    assert "searches" not in part("app.js", "function open() {", "\n}\n")
    assert "Object.assign(store, nothing());" in part("app.js", 'at("sign-out")', "\n});\n")


def test_a_copy_button_never_does_nothing() -> None:
    """Over plain HTTP from another computer a page has no `navigator.clipboard`."""
    button = part("entries.js", "const copyButton = ", "\n  );\n")
    assert '"aria-label": `Copy ${name}`' in button and "id: `copy-${name}`" in button
    copies = part("dom.js", "export async function copied(", "\n}\n")
    assert "if (navigator.clipboard) {" in copies
    assert 'document.execCommand("copy")' in copies
    told = part("app.js", "async copy(name, shownIn) {", "\n  },\n")
    assert "if (await copied(name, shownIn)) say(" in told and "else say(" in told


def test_only_a_load_that_a_command_keeps_going_can_be_cancelled() -> None:
    row = part("state.js", "function loadRow(", "\n}\n")
    assert "(mayAct || load.by_command) &&" in row
    assert 'load.by_command && button("cancel", "Cancel load", "")' in row
    assert '"aria-label": `${label} ${load.names[0] ?? load.alias}`' in row
    assert "id: id(what)," in row and '"data-next": id("load"),' in row
