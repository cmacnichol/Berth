import pytest

from berth.model_field import BadRequestBody, find_model


def test_only_the_value_changes() -> None:
    body = (
        '{ "a" : 1.0e0, "n":{"model":"inner"},\t"mödel":"é", "big":123456789012345678901,\r\n'
        '"model" : "caf\\u00e9/é" , "z":[ NaN, "\\ud800", -0.0 ] }\n'
    ).encode()
    found = find_model(body)
    assert found.name == "café/é"
    assert found.replace(body, 'new "name"') == body.replace(
        '"caf\\u00e9/é"'.encode(), b'"new \\"name\\""'
    )


def test_an_escaped_key_is_the_same_key() -> None:
    assert find_model(b'{"\\u006dodel":"m"}').name == "m"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"", "not a JSON object"),
        (b"[]", "not a JSON object"),
        (b'"model"', "not a JSON object"),
        (b'{"model":"m"', "not a JSON object"),
        (b'{"model":"m",}', "not a JSON object"),
        (b'{"model":"m"} x', "not a JSON object"),
        (b'{"model" "m"}', "not a JSON object"),
        (b'{"model":}', "not a JSON object"),
        (b'{"model":"\xff"}', "not a JSON object"),
        (b'{"a":' + b"[" * 200_000, "not a JSON object"),
        (b"{}", "no 'model' field"),
        (b'{"n":{"model":"inner"}}', "no 'model' field"),
        (b'{"model":3}', "non-empty string"),
        (b'{"model":""}', "non-empty string"),
        (b'{"model":null}', "non-empty string"),
        (b'{"model":"a","model":"b"}', "more than one"),
    ],
)
def test_unusable_bodies_are_refused_without_quoting_them(body: bytes, reason: str) -> None:
    with pytest.raises(BadRequestBody, match=reason) as refused:
        find_model(body)
    assert refused.value.__cause__ is None


def test_a_number_too_long_to_convert_is_skipped() -> None:
    assert find_model(b'{"n":' + b"9" * 10_000 + b',"model":"m"}').name == "m"
