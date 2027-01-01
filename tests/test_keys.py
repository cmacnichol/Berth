import logging
from collections.abc import Mapping
from pathlib import Path

import pytest

from berth.host_config import Keys
from berth.keys import KeyRing, clients_in
from berth.problems import ConfigError


class Clients:
    """Those in the file, read once more when a test asks for it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.clients: Mapping[bytes, str] = {}
        self.problems = self.read()

    def read(self) -> list[str]:
        self.clients, self.problems = clients_in(self.path)
        return self.problems


class Ring:
    """A key ring on a clock that a test moves."""

    def __init__(self, folder: Path) -> None:
        self.inference, self.admin = folder / "inference.keys", folder / "admin.key"
        self.inference.write_text("key-one\nkey-two\n")
        self.admin.write_text("admin-key\n")
        self.now = 100.0

    def open(self) -> KeyRing:
        self.clients = Clients(self.inference)
        config = Keys(admin_file=str(self.admin))
        return KeyRing(config, "berth.yml", self.clients, clock=lambda: self.now)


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
        (b"other\nkey-two\n", "keys.admin_file: line 2: this key is also an inference key"),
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


def test_a_changed_admin_file_is_read_again(ring: Ring) -> None:
    keys = ring.open()
    ring.admin.write_text("admin-new\n")
    assert keys.allows("admin", "Bearer admin-key")  # read again once a second at most
    ring.now += 1
    assert keys.allows("admin", "Bearer admin-new")
    assert not keys.allows("admin", "Bearer admin-key")


def test_a_file_that_goes_away_leaves_its_keys_and_an_empty_one_does_not(
    ring: Ring, caplog: pytest.LogCaptureFixture
) -> None:
    keys = ring.open()
    ring.admin.unlink()
    for _ in range(3):
        ring.now += 1
        assert keys.allows("admin", "Bearer admin-key")
    assert caplog.text.count("keys.admin_file: the file cannot be read") == 1
    ring.admin.write_text("")
    ring.now += 1
    assert not keys.allows("admin", "Bearer admin-key")
    ring.admin.write_text("admin-key")
    ring.now += 1
    assert keys.allows("admin", "Bearer admin-key")
    assert "admin-key" not in caplog.text
    assert str(ring.admin.parent) not in caplog.text


def test_an_admin_key_that_is_also_an_inference_key_later_gives_no_operator_access(
    ring: Ring, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    keys = ring.open()
    ring.admin.write_text("admin-key\nkey-one\n")
    ring.now += 1
    assert keys.allows("inference", "Bearer key-one")
    assert not keys.allows("admin", "Bearer key-one")
    assert keys.allows("admin", "Bearer admin-key")
    assert "keys.admin_file: line 2: this key is also an inference key" in caplog.text
    assert "key-one" not in caplog.text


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


_BAD_NAME = "has a wrong name after client=: it "
_SPACE = _BAD_NAME + "cannot contain spaces. Use '-', '_' or '.' instead, as in 'my-app'"
_CHARACTER = _BAD_NAME + "can have only the letters A to Z, digits, '-', '_' and '.'"
_MORE = "holds more than a key: only client=<name> may follow"
_SWAPPED = "starts with client=: the key comes first"

# What SECRET stands for is anything the user may have typed there.
WRONG_LINES = {
    "no name": ("key-SECRET client=", _BAD_NAME + "cannot be empty"),
    "a name with a space": ("key-SECRET client=SECRET app", _SPACE),
    "a space before the name": ("key-SECRET client= SECRET", _SPACE),
    "a name with another character": ("key-SECRET client=SECRET/app", _CHARACTER),
    "a name that is not ASCII": ("key-SECRET client=SECRETÄ", _CHARACTER),
    "a name that is too long": (
        "key-SECRET client=SECRET" + "x" * 35,
        _BAD_NAME + "can have at most 40 characters",
    ),
    "the name for keys without one": (
        "key-SECRET client=unnamed",
        _BAD_NAME + "cannot be 'unnamed': ",
    ),
    "a comment after the name": ("key-SECRET client=app # SECRET", _SPACE),
    "two names": ("key-SECRET client=app client=SECRET", _SPACE),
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
def test_a_wrong_line_is_named_and_not_repeated(ring: Ring, line: str, problem: str) -> None:
    ring.inference.write_text(f"# clients\nkey-one\n{line}\n", encoding="utf-8")
    keys, [said] = clients_in(ring.inference)
    assert said.startswith(f"line 3 {problem}")
    assert "\n" not in said
    assert "SECRET" not in said
    assert list(keys.values()) == ["unnamed"]


TWO_NAMES = {
    "two names": ("key-SECRET client=SECRET-a", "key-SECRET client=SECRET-b"),
    "a name, then none": ("key-SECRET client=SECRET-a", "key-SECRET"),
    "none, then a name": ("key-SECRET", "key-SECRET client=SECRET-a"),
}
_DIFFERS = "line 4 has the same key as line 2, but not the same name"


@pytest.mark.parametrize(("first", "second"), TWO_NAMES.values(), ids=TWO_NAMES)
def test_two_names_for_a_key(ring: Ring, first: str, second: str) -> None:
    ring.inference.write_text(f"key-one\n{first}\n\n{second}\n")
    assert clients_in(ring.inference)[1] == [_DIFFERS]


def test_only_digests_are_kept(ring: Ring) -> None:
    ring.inference.write_text("key-one client=app\nkey-two\n")
    keys = ring.open()
    assert keys.client("Bearer key-one") == "app"
    kept = repr([vars(file) for file in (ring.clients, keys._admin)]) + repr(vars(keys))
    for key in ("key-one", "key-two", "admin-key"):
        assert key not in kept
