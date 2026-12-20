import pytest

from rail_django.extensions.form.automation.computed import compute_field


@pytest.mark.unit
def test_compute_field_allows_safe_expressions():
    values = {"price": 10, "qty": 3, "firstName": "Ada", "lastName": "Lovelace"}
    assert compute_field("price * qty + 5", values) == 35
    assert compute_field("2 ** 10", values) == 1024
    assert compute_field("{{firstName}} {{lastName}}", values) == "Ada Lovelace"
    assert compute_field("price", values) == 10


@pytest.mark.unit
@pytest.mark.parametrize(
    "expression",
    [
        "9 ** 9 ** 9",
        "2 ** 1000000",
        '"x" * (10 ** 9)',
        '(10 ** 9) * "x"',
        "0 ** -1",
        "a" * 600,
    ],
)
def test_compute_field_blocks_dos_expressions(expression):
    assert compute_field(expression, {}) is None
