"""The web UI's files: who may get them, how, and that they keep to the management API.

How the page behaves in a browser is tried by hand (docs/smoke-test.md).
"""

import base64
import dataclasses
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import Files
from fake_engine import FakeEngine
from serving import run_async
from test_front_door import OPERATOR, USER, Door, door, echo

import berth
from berth.events import Event
from berth.instance import Measured
from berth.keys import client_name, one_key
from berth.loads import UNKNOWN, OtherWork, Phase, RequestState
from berth.management import _result
from berth.profile import EngineProfile
from berth.speed import Result, Speeds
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
    # The name of the drawing's format, and a link that nothing is loaded from.
    allowed = {
        "icon.svg": ["http://www.w3.org/2000/svg"],
        "index.html": ["https://github.com/cmacnichol/Berth"],
    }
    assert addresses == allowed.get(name, [])


def test_the_link_to_github_leaves_the_page_open() -> None:
    [link] = re.findall(r"<a [^>]*github[^>]*>[^<]+", SOURCES["index.html"])
    assert 'target="_blank" rel="noreferrer"' in link


def test_the_version_is_shown_to_who_has_signed_in() -> None:
    """Berth ends all sessions with an update, and asks for the version again after signing in. A
    form is not drawn again then, so this comes before the page is compared."""
    assert '<span id="version"></span>' in SOURCES["index.html"]
    draw = part("app.js", "function draw() {", "\n}\n")
    assert draw.index('at("version").textContent = version;') < draw.index("if (from === shown)")
    signing_out = part("app.js", 'at("sign-out").addEventListener(', "\n});\n")
    assert 'at("version").textContent = "";' in signing_out


def test_the_list_of_models_leaves_editing_and_new_workloads_to_the_page_of_each() -> None:
    drawn = part("entries.js", "export function modelsPage(", "\n}\n")
    assert "New workload" not in drawn and "Model default" not in drawn and '"Edit"' not in drawn
    assert 'href: editing("models", alias)' in drawn  # also when it cannot be served
    for page in ("export function modelPage(", "function catalogModelPage("):
        assert "modelHeading(alias)" in part("entries.js", page, "\n}\n")
    assert "New workload for ${alias}" in part("entries.js", "const modelHeading = ", "\n  );\n")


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
    assert '` Set to Denied there: ${one.incompatible_engines.join(", ")}.`' in page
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
        ("entries.js", "export function modelsPage(", 1),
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
    refreshed = part("dom.js", "export function refreshed(", "\n}\n")
    assert "else if (node.isEqualNode(old)) return;" in refreshed


def test_words_that_change_are_changed_in_place() -> None:
    """Else a time that goes on would take the focus and give it back, and a screen reader would
    read the element that has it out again."""
    refreshed = part("dom.js", "export function refreshed(", "\n}\n")
    in_place = "else if (sameElements([old], [node])) copyWords([old], [node]);\n"
    assert f"{in_place}    else old.replaceWith(node);" in refreshed
    same = part("dom.js", "function sameElements(", "\n}\n")
    assert "one.cloneNode(false).isEqualNode(others[i].cloneNode(false))" in same
    assert "replace" not in part("dom.js", "function copyWords(", "\n}\n")


def test_the_state_page_shows_the_times_that_state_has() -> None:
    row = part("state.js", "function loadRow(", "\n}\n")
    so_far = part("state.js", "const SO_FAR = {", "\n};")
    assert re.findall(r"^  (\w+): \(time\)", so_far, re.MULTILINE) == [
        *(Phase.PREPARING, Phase.WAITING, Phase.LOADING)
    ]
    assert "roughly(load.times[`${load.phase}_s`])" in row
    assert 'load.phase === "loaded" && fact("Loading took", exactly(load.times.loading_s))' in row
    assert "dated(state.failed_at[name])" in SCRIPTS["state.js"]
    left = part("state.js", "function idleUnload(", "\n}\n")
    assert "unloads_in_s: left" in left and "roughly(left)" in left


def test_the_state_page_says_what_each_level_of_memory_pressure_means() -> None:
    words = part("state.js", "const SHORT_OF_MEMORY = {", "\n};")
    levels = dict(re.findall(r'^  (\w+): "(.*)",$', words, re.MULTILINE))
    assert list(levels) == ["soft", "hard"]
    for text in levels.values():
        assert "no new requests begin" in text
        assert "unloads idle models" in text
    assert "abort" in levels["hard"] and "abort" not in levels["soft"]
    notice = part("state.js", "function engineNotice(", "\n}\n")
    assert "!engine.waits_for && !engine.problems.length && !engine.memory_pressure" in notice
    assert "engine.memory_pressure &&" in notice
    assert "SHORT_OF_MEMORY[engine.memory_pressure]" in notice


def test_the_state_page_shows_all_that_state_has_of_a_running_request() -> None:
    line = part("state.js", "function requestLine(", "\n}\n")
    taken, _, drawn = line.partition(" } = request;")
    fields = re.findall(r"(\w+)(?:: (\w+))?", taken.partition("const {")[2])
    assert [name for name, _ in fields] == [
        field.name for field in dataclasses.fields(RequestState)
    ]
    for name, short in fields:
        assert re.search(rf"\b{short or name}\b", drawn), name
    # No time where there is none, and no hope of output when nobody waits for it any more.
    ended = '(stopped && "Stopped by hand") || (left && gone);'
    assert f"const noClient = {ended}" in drawn
    # One of Berth's own has no client.
    assert 'gone = measurement ? "It has ended" : "Its client has left";' in drawn
    assert 'measurement ? "Berth measures it" : endpoint' in drawn
    assert re.search(r"noClient\s+\? .+ : h\(\"span\", null, last === null", drawn, re.DOTALL)
    assert "last === null ? NO_OUTPUT : `Last output ${roughly(last)} ago`" in drawn
    assert 'NO_OUTPUT = "No output yet, or not streamed"' in SCRIPTS["state.js"]
    assert "(mayAct || load.in_flight > 0) && running(load, act)," in SCRIPTS["state.js"]


def test_a_running_request_can_be_stopped_while_somebody_waits_for_it() -> None:
    line = part("state.js", "function requestLine(", "\n}\n")
    _, _, button = line.partition("!noClient &&")
    assert '"button"' in button and button.count("h(") == 1
    assert '"aria-label": `Stop request ${id} for ${name}`' in button  # apart for a screen reader
    # The page draws itself again every 2 s. The heading of its load gets the focus at the end.
    assert "id: `stop-${id}`" in button and '"data-next": next' in button
    assert "requestLine(one, `load-${id}`, act)" in SCRIPTS["state.js"]
    row = part("state.js", "function loadRow(", "\n}\n")
    assert "id = (what) => `${what}-${load.id}`" in row
    assert re.search(r'"h3",\s+\{ id: id\("load"\), tabindex: "-1" \}', row)

    question = part("state.js", "async function stop(", "\n}\n")
    assert "Stop request ${id} for ${name}?" in question and "danger: true" in question
    assert 'if (agreed) act({ id }, "stop");' in question
    assert "measurement\n        ? \"It is Berth's own" in question
    assert '`${what === "stop" ? "requests" : "loads"}/${id}/${what}`' in SCRIPTS["state.js"]
    # Such as that it has ended by itself meanwhile: said where the user is.
    act = "const act = (one, what, send = actOn) => attempt(send(one, what));"
    assert act in SCRIPTS["app.js"]
    _, _, failed = part("app.js", "async function attempt(", "\n}\n").partition("catch (error)")
    assert 'classList.add("in-view")' in failed


def test_the_state_page_ends_with_the_events_in_lines_that_all_have_the_same_elements() -> None:
    """Then an event that counts up, or pushes the oldest one out, changes only words."""
    line = part("state.js", "function eventLine(", "\n}\n")
    taken, _, drawn = line.partition(") {\n")
    fields = re.findall(r"\w+", taken)
    # The sentence has the names already.
    assert {*fields, "names", "alias"} == {field.name for field in dataclasses.fields(Event)}
    assert all(re.search(rf"\b{name}\b", drawn) for name in fields)
    assert "&&" not in drawn and drawn.count('h("span"') == drawn.count("h(") - 1 == 4
    assert re.search(r"times > 1 \? .+ : \"\"\),", drawn)

    page = part("state.js", "export function statePage(", "\n}\n")
    assert page.index('"Recent events"') > page.index('"Unavailable"')
    assert "state.events.map(eventLine)" in page


def test_nothing_that_refreshes_itself_is_read_out_by_itself() -> None:
    for name in ("state.js", "dom.js", "measurements.js", "usage.js"):
        assert not re.search(r'aria-live|"(alert|status|log)"', SCRIPTS[name])
    main = re.search(r"<main[^>]*>", SOURCES["index.html"])
    assert main and "aria-live" not in main[0] and "role" not in main[0]


def test_a_question_gives_the_focus_back_when_the_page_was_drawn_again_behind_it() -> None:
    asks = part("dom.js", "export function ask(", "\n}\n")
    assert "if (before?.isConnected) before.focus?.();" in asks
    assert "else if (before) focusAgain(before, document);" in asks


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


def test_the_state_page_shows_the_recent_requests_and_each_loads_rate() -> None:
    """A count that is not known says so, and is never a 0."""
    record = part("state.js", "function requestRecord(", "\n}\n")
    for name in ("input_tokens", "cached_tokens", "output_tokens"):
        assert f"known(one.{name})," in record
    assert 'number === null ? "Not known"' in record
    assert not re.search(r"\?\? 0\b|\|\| 0\b", SCRIPTS["state.js"])
    assert 'call("GET", "requests", { query: { limit: RECENT } })' in SCRIPTS["app.js"]
    assert "export const RECENT = 10;" in SCRIPTS["state.js"]
    assert "Berth forgets them when it ends." in SCRIPTS["state.js"]
    row = part("state.js", "function loadRow(", "\n}\n")
    assert "load.output_tokens_per_s !== null && fact(" in row


def test_the_usage_page_shows_what_is_not_known_beside_the_sums() -> None:
    page = SCRIPTS["usage.js"]
    assert 'call("GET", "usage", { query })' in page
    for word in ("client", "requested_model", "alias", "engine", "task", "hour", "day", "month"):
        assert re.search(rf"\b{word}\b", page), word
    assert "sum.tokens_unknown > 0 &&" in page and "row.tokens_unknown" in page
    assert 'state === "off"' in page and 'state === "not_written"' in page
    # What was chosen stays while the page is drawn again.
    assert '"data-keep": true' in part("usage.js", "function choices(", "\n}\n")
    assert 'if (name === "usage") return { name, live: true,' in SCRIPTS["app.js"]


def part(script: str, start: str, end: str) -> str:
    _, found, rest = SCRIPTS[script].partition(start)
    assert found, start
    return rest.partition(end)[0]


@pytest.mark.parametrize("page", ["workloadsPage", "modelsPage"])
def test_each_workload_and_model_has_a_load_button_beside_its_actions(page: str) -> None:
    listed = part("entries.js", f"export function {page}(", "\n}\n")
    given = r"\(context, (\w+), one, (`.-\$\{\1\}`)\),"
    beside = rf'class: "actions" \}},\s+loadButton{given}'
    [(name, link)] = re.findall(beside, listed)
    [measures] = re.findall(rf"\n\s+loadButton.+\n\s+measureButton{given}", listed)
    assert measures == (name, link)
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
    assert 'say(error.message, "bad", "State")' in load
    measure = part("app.js", "async measure(name) {", "\n  },\n")
    assert 'call("POST", "measurements", { body: { model: name } })' in measure
    assert 'has begun.`, "good", "Measurements")' in measure
    assert 'say(error.message, "bad", "Measurements")' in measure
    says = part("app.js", "function say(", "\n}\n")
    assert 'page ? [" ", h("a", { href: `#/${page.toLowerCase()}` }, `Go to ${page}`)' in says
    links = re.findall(r'href="#/(\w+)"', SOURCES["index.html"])
    assert {"state", "measurements"} <= {*links}
    # The list is long, and the message is at the top of the page.
    assert 'page ? " in-view"' in says
    assert re.search(r"\.notice\.in-view \{ position: sticky;", SOURCES["app.css"])


def test_only_a_name_for_chat_has_a_measure_button_whether_it_is_loaded_or_not() -> None:
    button = part("entries.js", "function measureButton(", "\n}\n")
    runs, _, rest = button.partition('if (one.served?.task !== "chat" || ')
    assert rest.startswith("one.reasons.length || rejected[name]) return null;")
    assert "loads" not in button
    assert '"aria-label": `Measure ${name}`' in rest
    # As for the load button: what it does depends on the name only, which its ID has.
    assert 'const place = { id: `measure-${name}`, "data-next": next };' in runs
    assert "measurements.running?.name === name" in runs
    assert 'h("span", { ...place, ' in runs and 'h("button", { ...place, ' in rest
    assert "const onclick = () => context.measure(name);" in rest


UNKNOWN_RESULT = Result(
    name="coding",
    at=datetime(2026, 12, 25, tzinfo=UTC),
    alias="coder",
    engine="llama",
    draft=None,
    context_length=None,
    was_loaded=False,
    loading_s=None,
    speeds=Speeds(None, None, None, None, None, None),
    measured=None,
    size=1,
    other_work=OtherWork(),
)


def test_the_measurements_page_shows_all_of_a_result() -> None:
    """And says which value is not known, which is never a 0."""
    page = SCRIPTS["measurements.js"]
    fields = _result(dataclasses.replace(UNKNOWN_RESULT, measured=Measured(1, "now")))
    for name in (*fields, *fields["measured"], *fields["other_work"]):
        assert re.search(rf"\b{name}\b", page), name
    for name, value in _result(UNKNOWN_RESULT).items():
        if value is not None or name in ("draft", "cached_tokens"):
            continue
        known = rf"one\.{name}(\?| === null|,|\))"
        assert re.search(known, page), name
    assert "value === null ? UNKNOWN : speed(value)" in page
    assert not re.search(r"\?\? 0\b|\|\| 0\b", page)


def test_the_measurement_that_runs_can_be_cancelled_on_its_page() -> None:
    now = part("measurements.js", "function now(", "\n}\n")
    assert "id: `cancel-${id}`" in now  # one of its own for each: an old button stays as it is
    assert 'act({ id }, "cancel", cancelIt)' in now
    assert "`measurements/${id}/cancel`" in SCRIPTS["measurements.js"]
    assert 'if (name === "measurements") return { name, live: true,' in SCRIPTS["app.js"]


def test_the_results_stay_a_table_for_a_screen_reader_when_the_page_is_narrow() -> None:
    page, style = part("dom.js", "export function records(", "\n}\n"), SOURCES["app.css"]
    for name in ("measurements.js", "state.js", "usage.js"):
        assert "records(" in SCRIPTS[name]
    for role in ("table", "rowgroup", "row", "columnheader", "rowheader", "cell"):
        assert f'role: "{role}"' in page
    assert '"data-label": columns[i + 1]' in page
    assert "content: attr(data-label)" in style
    assert "display: none" not in style.partition(".records {")[2].partition("\n\n")[0]


LISTS = ["workloadsPage", "modelsPage"]


def test_the_search_box_stays_while_the_page_is_drawn_again() -> None:
    """A new one would lose the cursor, and what an input method has not finished, every 2 s."""
    form = part("entries.js", "function searchForm(", "\n}\n")
    assert '"data-keep": true' in form
    assert "isSet" not in form  # what comes and goes with the first letter is not in it
    draws = part("dom.js", "export function refreshed(", "\n}\n")
    kept = "node.dataset?.keep !== undefined && node.id === old.id"
    assert f"else if ({kept}) refreshed(old, ...node.childNodes);" in draws
    assert "replaceChildren" not in draws and "show(" not in draws
    assert "if (focused && !focused.isConnected) focusAgain(focused, container);" in draws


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
    nothing = part("app.js", "const nothing = ", "const store")
    assert "searches: {} }," in nothing
    assert "requests: null, usage: null, usageChoice: USAGE_CHOICE" in nothing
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
    assert "shownIn.select();" in copies and "selectAllChildren(shownIn)" in copies
    told = part("app.js", "async copy(name, shownIn, what = name) {", "\n  },\n")
    assert "const done = await copied(name, shownIn);" in told
    assert "if (done) say(" in told and "else say(" in told


def test_a_generated_key_is_random_and_one_that_berth_takes() -> None:
    made = part("keys.js", "function newKey() {", "\n}\n")
    assert "crypto.getRandomValues(new Uint8Array(32))" in made  # there over plain HTTP too
    assert "return `berth-${" in made
    assert '.replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "")' in made
    assert "Math.random" not in SCRIPTS["keys.js"]
    for data in (bytes(32), b"\xff" * 32, b"\xfb\xef\xbe" * 11):
        key = "berth-" + base64.urlsafe_b64encode(data[:32]).decode().rstrip("=")
        assert one_key(key) == key and len(key) == 49


def test_only_a_new_inference_key_is_generated_without_being_asked_for() -> None:
    page = part("keys.js", "export function keysPage(", "\n}\n")
    assert re.search(r'id: "key-new",\s+generates: "at once",', page)
    assert page.count('generates: "at once"') == 1
    # An inference key that is changed, and the catalog's token. Not oMLX's or the provider's.
    assert page.count('generates: "when asked"') == 2
    assert re.search(r'what: "catalog\'s token",\s+generates: "when asked",', page)
    form = part("keys.js", "function keyForm(", "\n}\n")
    assert 'key.type = made ? "text" : "password";' in form


def test_no_message_holds_a_generated_key_and_it_goes_when_the_page_is_left() -> None:
    copy = part("keys.js", "async function copyKey(", "\n}\n")
    assert 'context.copy(field.value, field, "the key")' in copy
    told = part("app.js", "async copy(", "\n  },\n")
    assert "${name}" not in told
    # It is not in the store, which the page is compared by.
    assert "store" not in part("keys.js", "const newVisit = ", "\n});\n")
    left = part("app.js", 'window.addEventListener("hashchange"', "\n});\n")
    assert left.index("keysPageLeft();") < left.index("open();")
    # Signing out, and a session that ends, while the page stays behind the question.
    assert part("app.js", "function askForKey() {", "\n}\n").startswith("\n  forgetKeys();")
    assert 'window.addEventListener("pagehide", forgetKeys);' in SCRIPTS["app.js"]


def test_a_generated_key_stays_in_its_form_until_it_is_saved() -> None:
    page = part("keys.js", "export function keysPage(", "\n}\n")
    saves, _, stale = part("keys.js", "const send = async (", "\n  };\n").partition("} catch")
    assert saves.index("await call(") < saves.index("mine.drafts.delete(id);")
    assert "drafts" not in stale
    assert "if (visit.drafts.has(id)) open();" in page


def test_a_wrong_client_name_is_said_at_its_field_before_anything_is_sent() -> None:
    check = part("keys.js", "function clientFault(", "\n}\n")
    for name in ("my app", "my/app", "x" * 41, "unnamed"):
        with pytest.raises(ValueError) as wrong:
            client_name(name)
        assert f'return "{wrong.value}";' in check  # the same words as Berth's
    form = part("keys.js", "function keyForm(", "\n}\n")
    submit = form[form.index("const onsubmit") :]
    assert submit.index("showFault(wrong);") < submit.index("return;\n    }")
    assert submit.index("return;\n    }") < submit.index("await send(body)")
    assert '"Client", [name, fault], ' in form and "no spaces" in form
    assert "`${id}-client-fault ${id}-client-hint`" in form
    assert "maxlength" not in form  # it would cut a name that is pasted, without a word


def test_the_state_page_says_who_has_reserved_the_host_and_can_end_that() -> None:
    page = part("state.js", "export function statePage(", "\n}\n")
    assert "state.reservation && reservationNotice(state.reservation, endReservation)," in page
    notice = part("state.js", "function reservationNotice(", "\n}\n")
    assert "${holder} until ${clock(until)}" in notice
    assert 'id: "end-reservation"' in notice  # it keeps the focus when the reservation is renewed
    # What changes every second would have the page drawn again each time.
    assert "seconds_left" not in SCRIPTS["state.js"]
    assert "statePage(store, act, endReservation)" in SCRIPTS["app.js"]
    ends = part("app.js", "async function endReservation(", "\n}\n")
    assert 'if (sure) attempt(call("DELETE", "reservation"));' in ends


def test_only_a_load_that_a_command_keeps_going_can_be_cancelled() -> None:
    row = part("state.js", "function loadRow(", "\n}\n")
    assert "(mayAct || load.by_command) &&" in row
    assert 'load.by_command && button("cancel", "Cancel load", "")' in row
    assert '"aria-label": `${label} ${load.names[0] ?? load.alias}`' in row
    assert "id: id(what)," in row and '"data-next": id("load"),' in row
