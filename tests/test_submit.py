"""Tests for submitting a board up to JLCPCB's assembly draft."""

import re

import pytest

from jlcpcb_cli.core import submit

_TEMPLATES = (
    "pcb_goods_add_request.json",
    "bom_analyze_result_request.json",
    "assembly_price_request.json",
)
# The spike's placeholders: names with a number, and the 9000xx ids.
_PLACEHOLDER = re.compile(r"^[A-Za-z]+-\d+$")


def _leaves(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def _is_placeholder(value) -> bool:
    if isinstance(value, str):
        return bool(_PLACEHOLDER.match(value))
    return type(value) is int and 900000 <= value < 1000000


class TestTemplates:
    @pytest.mark.parametrize("name", _TEMPLATES)
    def test_template_ships_without_placeholders(self, name):
        template = submit._template(name)

        assert template
        assert [v for v in _leaves(template) if _is_placeholder(v)] == []
