"""The parts that the tests are run in on GitHub, `--part K/N` in conftest.py."""

import argparse

import pytest
from conftest import part, part_of


def test_each_test_is_in_one_part_and_each_part_has_some() -> None:
    names = [f"tests/test_a.py::test_b[{number}]" for number in range(300)]
    assert part_of(names[0], 1) == 1
    for parts in (2, 3):
        found = [part_of(name, parts) for name in names]
        assert set(found) == set(range(1, parts + 1))
        assert found == [part_of(name, parts) for name in names]
        assert all(found.count(number) > 60 for number in set(found))


@pytest.mark.parametrize("wrong", ["", "1", "0/3", "4/3", "1/0", "-1/3", "a/3", "1/3/3", "1.5/3"])
def test_a_part_that_there_is_not_is_refused(wrong: str) -> None:
    """Otherwise it would run no test, and that would look like success."""
    assert part("1/3") == (1, 3)
    with pytest.raises(argparse.ArgumentTypeError):
        part(wrong)
