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
        (b"other\nkey-two\n", "keys.admin_file: this key is also in inference_file"),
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
    assert "this key is also in inference_file" in caplog.text
    assert "admin-key" not in caplog.text
