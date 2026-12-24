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


@pytest.mark.parametrize(
    "body",
    [
        b'{"model":"m","lora_path":"/etc/hosts"}',
        b'{"lora_paths" : ["/etc/hosts"],"model":"m"}',
        b'{"model":"m","lora_path":null}',
        b'{"model":"m","a":{"lora_paths":[]}}',
        b'{"model":"m","a":[1,[{"b":{"lora_path":"x"}}]]}',
        b'{"model":"m","lora_\\u0070ath":"/etc/hosts"}',
        # The engine searches the text, and finds the name here too.
        b'{"model":"m","x\\"lora_paths":["/etc/hosts"]}',
        b'{"model":"m","a":{"x\\"lora_path":"/etc/hosts"}}',
    ],
)
def test_a_request_for_images_that_names_adapters(body: bytes) -> None:
    with pytest.raises(BadRequestBody, match="names adapter files") as refused:
        find_model(body, adapters=False)
    assert "etc" not in str(refused.value)
    assert find_model(body).name == "m"


def test_a_prompt_may_mention_adapters() -> None:
    body = (
        b'{"model":"m","prompt":"\\"lora_path\\": \\"/a\\", lora_paths","tags":["lora_path"],'
        b'"my_lora_path":1,"lora_scale":2}'
    )
    assert find_model(body, adapters=False).name == "m"
