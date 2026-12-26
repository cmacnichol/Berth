"""What of somebody else's text is let through, and that the rest is not."""

import time

import pytest

from berth.plain_text import plain

ALIASES = {"coder-7b", "team/writer"}


@pytest.mark.parametrize(
    "text",
    [
        "it waits for the user's approval",
        "waiting: does not fit on fast, 3.2 GB left in its budget and 21474836480 needed",
        "not enough room on fast below the high-water mark; 12.5% is free",
        "coder-7b is a dependency and follows team/writer: ask for the model that uses it",
        "'coder-7b' was assigned to slow (retired)",
        "a job failed: model-00001-of-00002.gguf has no config.json; the user retries it",
        "[Errno 28] No space left on device",
        "[Errno 5] Input/output error - 30s",
        "das Modell ist zurückgezogen, kein Platz für Änderungen",
    ],
)
def test_what_helps_an_operator_stays(text: str) -> None:
    assert plain(text, ALIASES) == text


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        # Addresses.
        ("http://catalog.example.lan:8190/files?token=abc123", "..."),
        ("<https://user:secret@files.example.lan/hf/a.gguf>", "<.../a.gguf>"),
        ("https://files.example.lan/get?file=/srv/a.gguf", "..."),
        ("https://files.example.lan/a.gguf#abc123", "..."),
        ("192.0.2.20", "..."),
        ("192.0.2.20:8190, 192.0.2.20/24 and 192.0.2", "... and ..."),
        ("[2001:db8::1]:8190, ::1 and fe80::", "... and ..."),
        ("host nas.example.lan:445 [('192.0.2.20', 445)]", "host ... 445)]"),
        ("mail someone@example.lan", "mail ..."),
        # Folders.
        ("/srv/models/hf/model.gguf", ".../model.gguf"),
        (r"D:\ai\models\model.safetensors.", ".../model.safetensors."),
        (r"\\nas.example.lan\models\config.json", ".../config.json"),
        ("file:///srv/models/model.gguf", ".../model.gguf"),
        ("~/models/model.gguf", ".../model.gguf"),
        ("[/srv/models/model.gguf]", "[.../model.gguf]"),
        ("models/hf and ../hf, /srv or ~", "... and ... or ..."),
        ("path=/srv/models/model.gguf", "..."),
        # Folders with spaces.
        ("/srv/my models/hf/model.gguf", ".../model.gguf"),
        ("/Users/me/Library/Application Support/Our Own Data/hf/a.gguf", ".../a.gguf"),
        (r"C:\Program Files\Our Models\hf is full", "... is full"),
        ("No space left on device: '/srv/my own models'", "No space left on device: ..."),
        ("""cannot read "/srv/bob's own models" now""", "cannot read ... now"),
        ("rename '/srv/a b/x.gguf' -> '/srv/c d/y.gguf'", "rename '.../x.gguf' -> '.../y.gguf'"),
        ("from /srv/a to /srv/b/c.gguf", "from ... to .../c.gguf"),
        # Keys, and names that Berth does not know.
        ("sk-test-1234567890", "..."),
        ("token=abcdef", "..."),
        ("abcdefghijklmnopqrstuvwxyz", "..."),
        ("1234567890123", "..."),
        ("3f2a9c1b8d7e", "..."),
        ("sk-test\u200b-1234567890", "..."),
        ("coder-8b is loaded by svc-berth", "... is loaded by ..."),
        ("it waits for service-user@nas on storage-host", "it waits for ... on ..."),
        ("hf_AbCdEfGh, Bearer:abc and localhost:8190", "... and ..."),
        ("example/other-GGUF is retired", "... is retired"),
        # Lines and signs.
        ("two\nlines\tand\x1b[31m more", "two lines and ... more"),
        ("", ""),
    ],
)
def test_what_could_be_private_is_left_out(text: str, shown: str) -> None:
    assert plain(text, ALIASES) == shown


def test_a_long_text_takes_no_long_time() -> None:
    """It may be 1 MiB, and other requests wait meanwhile. A quarter of that shows it too."""
    for part in ("/", "'", '"/', "a/", "'/ ", ".", ": ", "a.gguf", "("):
        text = part * (256 * 1024 // len(part))
        began = time.monotonic()
        plain(text, ALIASES)
        assert time.monotonic() - began < 5, part
