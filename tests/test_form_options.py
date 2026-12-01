"""Tests for the order form's option table."""

import pytest

from jlcpcb_cli.core.form_options import OPTIONS, via_coverings


@pytest.mark.parametrize(
    ("layers", "thickness", "offered"),
    [
        (1, 1.6, ("Tented", "Untented")),
        (2, 1.6, ("Tented", "Untented", "Plugged", "Epoxy Filled & Capped")),
        (2, 0.6, ("Tented", "Untented", "Plugged")),
        (
            4,
            1.6,
            (
                "Untented",
                "Plugged",
                "Epoxy Filled & Capped",
                "Copper paste Filled & Capped",
            ),
        ),
        (
            6,
            1.6,
            (
                "Epoxy Filled & Untented",
                "Epoxy Filled & Capped",
                "Copper paste Filled & Capped",
            ),
        ),
    ],
)
def test_via_coverings_follow_the_form_by_stack_up(layers, thickness, offered):
    assert via_coverings(layers, thickness) == offered


def test_option_keys_are_unique():
    keys = [option.key for option in OPTIONS]

    assert len(keys) == len(set(keys))


def test_conditions_depend_only_on_earlier_options():
    seen: set[str] = set()
    for option in OPTIONS:
        if option.when:
            assert set(option.when.depends_on) <= seen, option.key
        seen.add(option.key)

