import logging
from pathlib import Path

import pytest

from berth.host_config import Keys
from berth.keys import KeyRing
from berth.problems import ConfigError


class Ring:
    """A key ring on a clock that a test moves."""

    def __init__(self, folder: Path) -> None:
        self.inference, self.admin = folder / "inference.keys", folder / "admin.key"
        self.inference.write_text("key-one\nkey-two\n")
        self.admin.write_text("admin-key\n")
        self.now = 100.0

    def open(self) -> KeyRing:
        config = Keys(inference_file=str(self.inference), admin_file=str(self.admin))
        return KeyRing(config, "berth.yml", clock=lambda: self.now)


@pytest.fixture
def ring(tmp_path: Path) -> Ring:
    return Ring(tmp_path)


def test_each_key_opens_its_own_part_only(ring: Ring) -> None:
    keys = ring.open()
    for key in ("key-one", "key-two"):
        assert keys.allows("inference", f"Bearer {key}")
        assert not keys.allows("admin", f"Bearer {key}")
    assert keys.allows("admin", "bearer admin-key")
    assert not keys.allows("inference", "Bearer admin-key")


@pytest.mark.parametrize(
    "header",
    [None, "", "Bearer", "Bearer ", "key-one", "Basic key-one", "Bearer key", "Bearer key-one2"],
)
def test_anything_else_opens_nothing(ring: Ring, header: str | None) -> None:
    keys = ring.open()
    assert not keys.allows("inference", header)
    assert not keys.allows("admin", header)


def test_a_header_that_is_not_text_is_only_wrong(ring: Ring) -> None:
    assert not ring.open().allows("inference", "Bearer \udcff\udcfe")


def test_comments_empty_lines_and_a_byte_order_mark_are_skipped(ring: Ring) -> None:
    ring.inference.write_bytes(b"\xef\xbb\xbfkey-one\r\n\r\n# the gateway\r\n  key-two  \r\n")
    keys = ring.open()
    assert keys.allows("inference", "Bearer key-one")
    assert keys.allows("inference", "Bearer key-two")
    assert not keys.allows("inference", "Bearer # the gateway")
    assert not keys.allows("inference", "Bearer #")


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (b"", "keys.admin_file: the file holds no key"),
        (b"# only a comment\n", "keys.admin_file: the file holds no key"),
        (b"good-key\nsecret with spaces\n", "keys.admin_file: line 2 is not a key"),
        ("schlüssel".encode(), "keys.admin_file: line 1 is not a key"),
        ("secret".encode("utf-16"), "keys.admin_file: the file is not UTF-8 text"),
        (b"other\nkey-two\n", "keys.admin_file: line 2: this key is also in inference_file"),
        (b"good-key client=secret\n", "keys.admin_file: line 1 is not a key"),
        (None, "keys.admin_file: the file cannot be read"),
    ],
)
def test_files_berth_does_not_start_with(ring: Ring, content: bytes | None, problem: str) -> None:
    if content is None:
        ring.admin.unlink()
    else:
        ring.admin.write_bytes(content)
    with pytest.raises(ConfigError) as error:
        ring.open()
    assert problem in str(error.value)
    assert "secret" not in str(error.value)
    assert str(ring.admin.parent) not in str(error.value)


def test_changed_files_are_read_again(ring: Ring) -> None:
    keys = ring.open()
    ring.inference.write_text("key-two\nkey-three\n")
    ring.admin.write_text("admin-new\n")
    assert keys.allows("inference", "Bearer key-one")  # read again once a second at most
    ring.now += 1
    assert not keys.allows("inference", "Bearer key-one")
    assert keys.allows("inference", "Bearer key-two")
    assert keys.allows("inference", "Bearer key-three")
    assert keys.allows("admin", "Bearer admin-new")
    assert not keys.allows("admin", "Bearer admin-key")


def test_a_file_that_goes_away_leaves_its_keys_and_an_empty_one_does_not(
    ring: Ring, caplog: pytest.LogCaptureFixture
) -> None:
    keys = ring.open()
    ring.inference.unlink()
    for _ in range(3):
        ring.now += 1
        assert keys.allows("inference", "Bearer key-one")
    assert caplog.text.count("keys.inference_file: the file cannot be read") == 1
    ring.inference.write_text("")
    ring.now += 1
    assert not keys.allows("inference", "Bearer key-one")
    ring.inference.write_text("key-one")
    ring.now += 1
    assert keys.allows("inference", "Bearer key-one")
    assert "key-one" not in caplog.text
    assert str(ring.inference.parent) not in caplog.text


def test_a_key_written_to_both_files_later_gives_no_operator_access(
    ring: Ring, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    keys = ring.open()
    ring.inference.write_text("key-one\nadmin-key\n")
    ring.now += 1
    assert keys.allows("inference", "Bearer admin-key")
    assert not keys.allows("admin", "Bearer admin-key")
    assert "keys.admin_file: line 1: this key is also in inference_file" in caplog.text
    assert "admin-key" not in caplog.text


# --- The names of clients ---


def test_the_name_behind_each_key(ring: Ring) -> None:
    ring.inference.write_text(
        "# clients\n"
        "key-one client=story-app\n"
        "key-two   client=gateway  \n"
        "key-three\n"
        "key-four client=gateway\n"  # as while a key is being replaced
        f"key-five client={'aZ09-_.' * 6:.40}\n"
    )
    keys = ring.open()
    names = {
        "key-one": "story-app",
        "key-two": "gateway",
        "key-three": "unnamed",
        "key-four": "gateway",
        "key-five": ("aZ09-_." * 6)[:40],
    }
    for key, name in names.items():
        assert keys.client(f"Bearer {key}") == name
        assert keys.allows("inference", f"Bearer {key}")
        assert not keys.allows("admin", f"Bearer {key}")


@pytest.mark.parametrize(
    "header",
    [
        None,
        "Bearer guess",
        "Bearer admin-key",
        "Bearer story-app",
        "Bearer client=story-app",
        "Bearer key-one client=story-app",
        "key-one",
    ],
)
def test_nothing_else_has_a_client(ring: Ring, header: str | None) -> None:
    ring.inference.write_text("key-one client=story-app\n")
    keys = ring.open()
    assert keys.client(header) is None
    assert not keys.allows("inference", header)


def test_the_same_line_twice_is_no_mistake(ring: Ring) -> None:
    ring.inference.write_text("key-one\nkey-two client=app\nkey-one\nkey-two client=app\n")
    keys = ring.open()
    assert keys.client("Bearer key-one") == "unnamed"
    assert keys.client("Bearer key-two") == "app"


def test_a_changed_name_counts_within_a_second(
    ring: Ring, caplog: pytest.LogCaptureFixture
) -> None:
    keys = ring.open()
    for line, name in (
        ("key-one client=before", "before"),
        ("key-one client=after", "after"),
        ("key-one", "unnamed"),
    ):
        former = keys.client("Bearer key-one")
        ring.inference.write_text(f"{line}\n")
        ring.now += 0.9
        assert keys.client("Bearer key-one") == former
        ring.now += 0.1
        assert keys.client("Bearer key-one") == name
    assert caplog.text == ""


_BAD_NAME = "has a wrong name after client="
_MORE = "holds more than a key: only client=<name> may follow"
_SWAPPED = "starts with client=: the key comes first"

# What SECRET stands for is anything the user may have typed there.
WRONG_LINES = {
    "no name": ("key-SECRET client=", _BAD_NAME),
    "a name with a space": ("key-SECRET client=SECRET app", _BAD_NAME),
    "a space before the name": ("key-SECRET client= SECRET", _BAD_NAME),
    "a name with another character": ("key-SECRET client=SECRET/app", _BAD_NAME),
    "a name that is not ASCII": ("key-SECRET client=SECRETÄ", _BAD_NAME),
    "a name that is too long": ("key-SECRET client=SECRET" + "x" * 35, _BAD_NAME),
    "the name for keys without one": ("key-SECRET client=unnamed", _BAD_NAME),
    "a comment after the name": ("key-SECRET client=app # SECRET", _BAD_NAME),
    "two names": ("key-SECRET client=app client=SECRET", _BAD_NAME),
    "a name without the word": ("key-SECRET SECRET", _MORE),
    "a name before the key": ("SECRET key-SECRET", _MORE),
    "a comment after the key": ("key-SECRET # SECRET", _MORE),
    "another word": ("key-SECRET Client=SECRET", _MORE),
    "a space in the word": ("key-SECRET client =SECRET", _MORE),
    "a tab": ("key-SECRET\tclient=SECRET", "is not a key"),
    "the word before the key": ("client=SECRET key-SECRET", _SWAPPED),
    "only a name": ("client=SECRET", _SWAPPED),
}


@pytest.mark.parametrize(("line", "problem"), WRONG_LINES.values(), ids=WRONG_LINES)
def test_berth_does_not_start_with_a_wrong_line(ring: Ring, line: str, problem: str) -> None:
    ring.inference.write_text(f"# clients\nkey-one\n{line}\n", encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        ring.open()
    said = str(error.value)
    assert said.startswith(f"berth.yml: keys.inference_file: line 3 {problem}")
    assert "\n" not in said
    assert "SECRET" not in said
    assert str(ring.inference.parent) not in said


@pytest.mark.parametrize(("line", "problem"), WRONG_LINES.values(), ids=WRONG_LINES)
def test_a_wrong_line_is_ignored_while_berth_runs(
    ring: Ring, caplog: pytest.LogCaptureFixture, line: str, problem: str
) -> None:
    caplog.set_level(logging.DEBUG)
    ring.inference.write_text("key-one client=app\nkey-SECRET\n")
    keys = ring.open()
    assert keys.client("Bearer key-SECRET") == "unnamed"
    ring.inference.write_text(f"{line}\nkey-one client=app\n", encoding="utf-8")
    for _ in range(3):
        ring.now += 1
        assert keys.client("Bearer key-one") == "app"
        for word in (line, *line.split()):
            header = f"Bearer {word}"
            assert keys.client(header) is None
            assert not keys.allows("inference", header)
            assert not keys.allows("admin", header)
    [said] = caplog.messages  # once
    assert said.startswith(f"keys.inference_file: line 1 {problem}")
    assert "SECRET" not in caplog.text
    assert str(ring.inference.parent) not in caplog.text


TWO_NAMES = {
    "two names": ("key-SECRET client=SECRET-a", "key-SECRET client=SECRET-b", "SECRET-a"),
    "a name, then none": ("key-SECRET client=SECRET-a", "key-SECRET", "SECRET-a"),
    "none, then a name": ("key-SECRET", "key-SECRET client=SECRET-a", "unnamed"),
}
_DIFFERS = "keys.inference_file: line 4 has the same key as line 2, but not the same name"


@pytest.mark.parametrize(("first", "second", "_"), TWO_NAMES.values(), ids=TWO_NAMES)
def test_berth_does_not_start_with_two_names_for_a_key(
    ring: Ring, first: str, second: str, _: str
) -> None:
    ring.inference.write_text(f"key-one\n{first}\n\n{second}\n")
    with pytest.raises(ConfigError) as error:
        ring.open()
    assert str(error.value) == f"berth.yml: {_DIFFERS}"


@pytest.mark.parametrize(("first", "second", "name"), TWO_NAMES.values(), ids=TWO_NAMES)
def test_the_first_of_two_names_counts_while_berth_runs(
    ring: Ring, caplog: pytest.LogCaptureFixture, first: str, second: str, name: str
) -> None:
    caplog.set_level(logging.DEBUG)
    keys = ring.open()
    ring.inference.write_text(f"key-one\n{first}\n\n{second}\n")
    for _ in range(3):
        ring.now += 1
        assert keys.client("Bearer key-SECRET") == name
        assert keys.client("Bearer key-one") == "unnamed"
    assert caplog.messages == [_DIFFERS]


def test_an_ignored_line_does_not_count_as_the_first(ring: Ring) -> None:
    keys = ring.open()
    ring.inference.write_text("key-one client=bad/name\nkey-one client=app\n")
    ring.now += 1
    assert keys.client("Bearer key-one") == "app"


def test_a_key_with_a_name_that_is_also_the_operators(
    ring: Ring, caplog: pytest.LogCaptureFixture
) -> None:
    keys = ring.open()
    ring.inference.write_text("key-one\nadmin-key client=story-app\n")
    problem = "keys.admin_file: line 1: this key is also in inference_file"
    ring.now += 1
    assert keys.client("Bearer admin-key") == "story-app"
    assert not keys.allows("admin", "Bearer admin-key")
    [said] = caplog.messages
    with pytest.raises(ConfigError) as error:
        ring.open()
    for text in (said, str(error.value)):
        assert problem in text
        assert "admin-key" not in text and "story-app" not in text


def test_only_digests_are_kept(ring: Ring) -> None:
    ring.inference.write_text("key-one client=app\nkey-two\n")
    keys = ring.open()
    assert keys.client("Bearer key-one") == "app"
    kept = repr([vars(file) for file in (keys._inference, keys._admin)]) + repr(vars(keys))
    for key in ("key-one", "key-two", "admin-key"):
        assert key not in kept
