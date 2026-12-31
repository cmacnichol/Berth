"""Reading a form with a picture or a recording, against a copy of how `mlx-serve` reads it."""

import random

import pytest
from mlx_serve_form import read_form

from berth.model_field import BadRequestBody
from berth.model_part import find_model_part

KIND = "multipart/form-data; boundary=XyZ"
PICTURE = bytes(range(256)) + b"\r\n--Xy\r\n\r\n--"


def part(name: str, value: bytes = b"1", more: str = "") -> bytes:
    head = f'--XyZ\r\nContent-Disposition: form-data; name="{name}"{more}\r\n\r\n'
    return head.encode() + value + b"\r\n"


def form(*parts: bytes) -> bytes:
    return b"".join(parts) + b"--XyZ--\r\n"


IMAGE = part("image", PICTURE, '; filename="a; name=model.png"\r\nContent-Type: image/png')
MODEL = part("model", b"draw")
PROMPT = part("prompt", "a café with lora_path and lora_scales".encode())
WHOLE = form(PROMPT, MODEL, IMAGE)


@pytest.mark.parametrize("quoted", [False, True])
def test_only_the_value_changes(quoted: bool) -> None:
    kind = 'Multipart/Form-Data;boundary="XyZ"' if quoted else KIND
    found = find_model_part(WHOLE, kind)
    assert found.name == "draw"
    sent = found.replace(WHOLE, "painter-4bit")
    assert sent == form(PROMPT, part("model", b"painter-4bit"), IMAGE)
    assert read_form(sent, kind)[1:] == [("model", b"painter-4bit"), ("image", PICTURE)]


def test_an_empty_part_and_no_line_end_after_the_form() -> None:
    body = form(part("size", b""), MODEL).removesuffix(b"\r\n")
    assert find_model_part(body, KIND).name == "draw"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (form(PROMPT, IMAGE), "no part 'model'"),
        (form(MODEL, IMAGE, MODEL), "more than one part 'model'"),
        (form(part("model", b"")), "must be a name"),
        (form(part("model", b"\xff")), "must be a name"),
        *(
            (form(MODEL, part(name, b'["/etc/hosts"]')), "adapter files")
            for name in ("lora_path", "lora_paths", "lora_scale", "lora_scales")
        ),
        (b"", "for certain"),
        (b'{"model":"draw"}', "for certain"),
        (b"before\r\n" + WHOLE, "for certain"),
        (WHOLE + b"after", "for certain"),
        (WHOLE.removesuffix(b"--XyZ--\r\n"), "for certain"),
        (WHOLE.replace(b"--XyZ--", b"--XyZ-"), "for certain"),
        (WHOLE.replace(b"\r\n", b"\n"), "for certain"),
        (form(MODEL, part("prompt", b"a--XyZb")), "for certain"),
        (form(MODEL, part("prompt", b"a--XyZ\r\nb")), "for certain"),
        (form(MODEL, part("prompt", b"a--XyZ--")), "for certain"),
        (form(MODEL.replace(b'"model"', b"model")), "for certain"),
        (form(MODEL.replace(b'"model"', b'"mo\\"del"')), "for certain"),
        (form(MODEL.replace(b"Disposition:", b"Disposition :")), "for certain"),
        (form(MODEL.replace(b"; name", b";\r\n name")), "for certain"),
        (form(MODEL.replace(b"Content-Disposition", b"Content-Type")), "for certain"),
        (form(MODEL.replace(b"name=", b'filename="; name=x"; name=')), "for certain"),
        (form(part("model", b"draw", '; filename="a"')), "for certain"),
        # One engine reads the first of two names, another the last.
        *(
            (form(MODEL, part("ignored", more=more)), "for certain")
            for more in (
                '; name="model"',
                "; name=model",
                ';name="model"',
                '; NAME="model"',
                "; name*=utf-8''model",
                '; name*0="mod"; name*1="el"',
                '; filename="a.wav"; name="model"',
                '; filename=a.wav; name="model"',
                '; filename="a\\"; name=\\"model"',
                '; filename="a.wav" name="model"',
                '; filename="a.wav"; filename="b.wav"',
                "; filename*=utf-8''a.wav; name=model",
                "; size=1",
                ";",
            )
        ),
        (form(part("prompt", more='\r\nContent-Disposition: form-data; name="x"')), "for certain"),
        (form(MODEL, *[PROMPT] * 256), "for certain"),
    ],
)
def test_forms_that_are_refused_without_quoting_them(body: bytes, reason: str) -> None:
    with pytest.raises(BadRequestBody, match=reason) as refused:
        find_model_part(body, KIND)
    assert refused.value.__cause__ is None
    assert "etc" not in str(refused.value)


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("", "takes a multipart form$"),
        ("application/json", "takes a multipart form$"),
        ("application/x-www-form-urlencoded", "takes a multipart form$"),
        ("multipart/form-data", "no boundary"),
        ("multipart/form-data; boundary=", "no boundary"),
        ("multipart/form-data; boundary=" + "x" * 71, "no boundary"),
        ("multipart/form-data; boundary=XyZ; boundary=abc", "no boundary"),
        ("multipart/form-data; x-boundary=abc; boundary=XyZ", "no boundary"),
        ('multipart/form-data; boundary="Xy Z"', "no boundary"),
        ("multipart/form-data; boundary=XyZ,multipart/form-data; boundary=abc", "no boundary"),
    ],
)
def test_the_kind_of_body(kind: str, reason: str) -> None:
    with pytest.raises(BadRequestBody, match=reason):
        find_model_part(WHOLE, kind)


def test_a_boundary_that_is_in_the_new_name() -> None:
    body = WHOLE.replace(b"XyZ", b"4bit")
    found = find_model_part(body, KIND.replace("XyZ", "4bit"))
    with pytest.raises(BadRequestBody, match="boundary"):
        found.replace(body, "painter--4bit")


def test_what_berth_accepts_the_engine_reads_in_the_same_way() -> None:
    """Forms that are damaged at random. The ones Berth accepts have one model for both, the name
    it was given, and no adapters."""
    chance = random.Random(1)
    pieces = [
        *(b"--XyZ", b"--XyZ--", b"\r\n", b"\n", b"\r\n\r\n", b"--", b'"', b";", b" ", b"\\", b""),
        *(b"name=", b'name="model"', b'; name="lora_paths"', b"filename=", b"Content-Disposition:"),
        *(MODEL, PROMPT, part("lora_paths"), b"model", b"lora_path", b"\x00", b"-"),
    ]
    refused = {"lora_path", "lora_paths", "lora_scale", "lora_scales"}
    accepted = 0
    for _ in range(30_000):
        body = form(PROMPT, MODEL, part("image", b"pixels", '; filename="a.png"'), part("n"))
        for _ in range(chance.randint(1, 3)):
            start = chance.randrange(len(body) + 1)
            end = min(len(body), start + chance.choice([0, 0, 1, 2, 5, 40]))
            body = body[:start] + chance.choice(pieces) + body[end:]
        try:
            found = find_model_part(body, KIND)
        except BadRequestBody:
            continue
        accepted += 1
        before, after = read_form(body, KIND), read_form(found.replace(body, "painter"), KIND)
        assert [value for name, value in before if name == "model"] == [found.name.encode()], body
        assert after == [(n, b"painter" if n == "model" else value) for n, value in before], body
        assert refused.isdisjoint(name for name, _ in after), body
    assert accepted > 1_000


@pytest.mark.parametrize(
    "more",
    [
        '; filename="a.wav"',
        ';filename=""',
        '; filename="a b; name=x é%22.wav"',
        "; filename=\"a.wav\"; filename*=utf-8''%C3%A9.wav",
        "; filename*=UTF-8''a.wav",
    ],
)
def test_a_file_name_is_all_that_may_follow_the_name(more: str) -> None:
    body = form(part("file", b"sound", more), MODEL)
    assert find_model_part(body, KIND).name == "draw"
