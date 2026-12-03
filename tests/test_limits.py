"""Tests for JLCPCB's server-side limits, judged without the server."""

import pytest

from jlcpcb_cli.core import limits
from jlcpcb_cli.core.limits import EconomicEntry, Size

_SELECTION = {"pcba.type": "Economic", "pcb.quantity": 5}
# The fields of an Economic order's form state that efabb ka() reads.
_FORM = {
    "plateType": 1,
    "stencilLayer": 2,
    "stencilPly": "2.0",
    "stencilCounts": 5,
    "adornColor": "Green",
    "adornBestrow": 3,
    "adornPut": "HASL(with lead)",
    "cuprumThickness": 1,
    "castellatedHoles": "no",
    "goldFingerBevel": 0,
    "patchType": "all",
    "customerSestencilType": 1,
}


def _entry(**fields: str) -> EconomicEntry:
    base = {
        "plateType": "1",
        "stencilLayer": "2",
        "stencilPly": "2",
        "maxStencilCounts": "30",
        "adornColor": "Green",
        "adornBestrow": "1,2,3",
        "adornPut": "HASL(with lead),ENIG-RoHS",
        "cuprumThickness": "1",
        "halfHole": "no",
        "goldFingerBevel": "0",
        "selectPatch": "1",
        "smallestHole": "",
        "minLengthWidth": "",
        "maxLengthWidth": "",
    }
    return EconomicEntry(base | fields)


def _takes(entry: EconomicEntry, size: Size | None = None, **form) -> bool:
    return not limits.economic_problems([entry], _FORM | form, _SELECTION, size)


class TestJsString:
    @pytest.mark.parametrize(
        ("value", "text"),
        [(None, "null"), (True, "true"), (2.0, "2"), (1.6, "1.6"), (30, "30"), ("x", "x")],
    )
    def test_gives_what_javascript_does(self, value, text):
        assert limits.js_string(value) == text


class TestEconomicEntry:
    def test_whole_thickness_takes_the_forms_decimal_one(self):
        # efabb ka() adds ".0" to a stencilPly without a point.
        assert _takes(_entry())

    def test_listed_fields_take_any_value_they_contain(self):
        assert _takes(_entry(adornBestrow="2,3"))
        assert not _takes(_entry(adornBestrow="1,2"))
        assert not _takes(_entry(adornPut="ENIG-RoHS"))

    def test_other_fields_must_equal_the_forms(self):
        assert not _takes(_entry(adornColor="Black"))
        assert not _takes(_entry(stencilLayer="4"))

    def test_field_empty_in_the_entry_takes_nothing(self):
        assert not _takes(_entry(adornColor=""))

    def test_field_the_form_does_not_have_takes_nothing(self):
        assert not _takes(_entry(someNewField="yes"))

    def test_quantity_up_to_the_maximum(self):
        assert _takes(_entry(maxStencilCounts="5"))
        assert not _takes(_entry(maxStencilCounts="4"))

    def test_castellated_holes_and_chamfer_must_match(self):
        assert not _takes(_entry(halfHole="yes"))
        assert _takes(_entry(halfHole="yes"), castellatedHoles="yes")
        assert not _takes(_entry(), goldFingerBevel=3)
        assert _takes(_entry(goldFingerBevel="1"), goldFingerBevel=3)

    def test_partial_assembly_needs_select_patch_1(self):
        assert _takes(_entry(selectPatch="1"), patchType="no")
        assert not _takes(_entry(selectPatch="0"), patchType="no")
        assert _takes(_entry(selectPatch="0"))

    def test_smallest_hole_from_4_layers_must_list_the_chosen_one(self):
        chosen = {
            "stencilLayer": 4,
            "advancedOptionsActive": [
                {"serviceConfigCode": "MVHC", "configOptionShow": "0.3mm/(0.4/0.45MM)"}
            ],
        }
        listed = _entry(stencilLayer="4", smallestHole="0.3mm/(0.4/0.45mm)")
        other = _entry(stencilLayer="4", smallestHole="0.2mm/(0.3/0.35mm)")

        assert _takes(listed, **chosen)
        assert not _takes(other, **chosen)
        assert _takes(_entry(smallestHole="0.2mm/(0.3/0.35mm)"))

    @pytest.mark.parametrize(
        ("bounds", "size", "takes"),
        [
            ({"maxLengthWidth": "10x5"}, Size(100, 50), True),
            ({"maxLengthWidth": "10x5"}, Size(50, 100), True),
            ({"maxLengthWidth": "10x5"}, Size(100.1, 50), False),
            ({"minLengthWidth": "7x7"}, Size(70, 70), True),
            ({"minLengthWidth": "7x7"}, Size(69.9, 80), False),
        ],
    )
    def test_size_fields_are_cm_either_way_round(self, bounds, size, takes):
        assert _takes(_entry(**bounds), size) is takes

    def test_size_fields_wait_for_the_size(self):
        assert _takes(_entry(maxLengthWidth="1x1"))

    def test_size_it_cannot_read_takes_nothing(self):
        assert not _takes(_entry(maxLengthWidth="40"), Size(10, 10))

    def test_panel_by_customer_multiplies_columns_and_rows(self):
        # efabb ka() (~27465): columns times width, rows times length.
        panel = {"customerSestencilType": 2, "customerSestencilX": 3, "customerSestencilY": 2}
        entry = _entry(maxLengthWidth="6x5")

        assert _takes(entry, Size(25, 20), **panel)
        assert not _takes(entry, Size(25, 21), **panel)

    def test_problem_names_the_quantity_when_only_it_is_too_high(self):
        problems = limits.economic_problems(
            [_entry(maxStencilCounts="4")], _FORM, _SELECTION
        )

        assert problems == [
            'pcba.type: "Economic" takes at most 4 of these boards, and '
            'pcb.quantity is 5; set "Standard"'
        ]

    def test_standard_is_not_judged(self):
        assert not limits.economic_problems(
            [], _FORM, _SELECTION | {"pcba.type": "Standard"}
        )


_RAILS = {"pcba.type": "Standard", "pcba.fiducials": "Added by JLCPCB"}


class TestEdgeRails:
    @pytest.mark.parametrize(
        ("detected", "ordered"),
        [
            # Go: each side under 70 mm takes rails of at least 5 mm a side.
            (Size(60, 100), Size(70, 100)),
            (Size(66, 66), Size(76, 76)),
            (Size(50, 100), Size(70, 100)),
            (Size(69.5, 120), Size(79.5, 120)),
            # Qo: both sides of 70 mm or more, the shorter one takes 10 mm.
            (Size(207.3, 243.3), Size(217.3, 243.3)),
            (Size(96, 72), Size(96, 82)),
            (Size(220.12, 256.12), Size(230.12, 256.12)),
            (Size(70, 70), Size(80, 70)),
        ],
    )
    def test_rails_enlarge_the_board_as_the_form_does(self, detected, ordered):
        rails = limits.edge_rails(detected, _RAILS)

        assert rails.ordered == ordered
        assert rails.added == Size(
            round(ordered.length_mm - detected.length_mm, 6),
            round(ordered.width_mm - detected.width_mm, 6),
        )

    @pytest.mark.parametrize(
        "selection",
        [
            {"pcba.type": "Standard", "pcba.fiducials": "Added by Customer"},
            {"pcba.type": "Economic"},
        ],
    )
    def test_no_rails_without_jlcpcbs_fiducials_on_standard(self, selection):
        rails = limits.edge_rails(Size(60, 100), selection)

        assert rails == limits.Rails(ordered=Size(60, 100), added=Size(0, 0))


_FULLY, _RANDOM = "Flying Probe Fully Test", "Flying Probe Random Test"
_NOT_TEST = "Not Test"
_LEFT_OUT = ("pcb.electrical_test",)
_TWO_LAYERS = {
    "pcb.layers": 2,
    "pcb.electrical_test": _FULLY,
    "pcb.castellated_holes": False,
    "pcb.color": "Green",
}
# A board with a side under the 20 mm from which efabb offers Fully Test on
# a batch order below 4 layers (~41750).
_SMALL = Size(50, 19.9)


def _selection(**selection) -> dict:
    return _TWO_LAYERS | {f"pcb.{key}": value for key, value in selection.items()}


def _forced(order_type: str, size: Size = Size(100, 100), **selection) -> dict:
    return limits.order_forced(
        order_type, size, None, _selection(**selection), _LEFT_OUT
    )


def _problems(order_type: str, size: Size, **selection) -> list[str]:
    return limits.electrical_test_problems(order_type, size, _selection(**selection))


class TestTestTheOrderForces:
    def test_small_two_layer_batch_order_takes_random_test(self):
        # Fully Test is disabled there, and fa() (~27301-27308) takes it to
        # Random Test.
        assert _forced("batch", _SMALL) == {"pcb.electrical_test": _RANDOM}

    @pytest.mark.parametrize("size", [Size(20, 20), Size(100, 100)])
    def test_two_layer_batch_order_takes_random_test_whatever_the_size(self, size):
        # Sr() sets Random Test on a 2-layer batch order (~29353-29355),
        # though the form still offers Fully Test from 20 mm a side.
        assert _forced("batch", size) == {"pcb.electrical_test": _RANDOM}

    def test_two_layer_example_order_keeps_the_default_fully_test(self):
        assert _forced("example", _SMALL) == {}

    @pytest.mark.parametrize("layers", [4, 6])
    def test_four_or_more_layers_keep_fully_test(self, layers):
        assert _forced("batch", Size(10, 10), layers=layers) == {}

    def test_stated_test_is_not_forced(self):
        assert limits.order_forced("batch", _SMALL, None, _TWO_LAYERS, ()) == {}

    def test_castellated_holes_keep_fully_test_from_20_mm_a_side(self):
        assert _forced("batch", Size(20, 20), castellated_holes=True) == {}

    def test_small_castellated_batch_order_takes_random_test(self):
        # fa() (~27301-27308) takes the disabled Fully Test to Random Test,
        # which castellated holes keep under 20 mm a side (~27286-27295).
        assert _forced("batch", _SMALL, castellated_holes=True) == {
            "pcb.electrical_test": _RANDOM
        }

    def test_small_one_layer_batch_order_takes_not_test(self):
        # Sr() sets Not Test at 1 layer (~29351) after fa() has taken the
        # disabled Fully Test to Random Test.
        assert _forced("batch", _SMALL, layers=1) == {"pcb.electrical_test": _NOT_TEST}

    @pytest.mark.parametrize(
        ("order_type", "size"), [("example", _SMALL), ("batch", Size(20, 20))]
    )
    def test_one_layer_order_keeps_fully_test_where_the_form_offers_it(
        self, order_type, size
    ):
        assert _forced(order_type, size, layers=1) == {}

    def test_not_test_the_config_rules_out_is_not_forced(self):
        # Not Test is not offered on Purple, so stage C asks for a test.
        assert _forced("batch", _SMALL, layers=1, color="Purple") == {}


class TestTestTheOrderOffers:
    @pytest.mark.parametrize(
        ("size", "fails"),
        [(Size(20, 20), False), (Size(50, 19.99), True), (Size(19.99, 50), True)],
    )
    def test_fully_test_on_a_batch_order_needs_both_sides_of_20_mm(
        self, size, fails
    ):
        problems = limits.electrical_test_problems("batch", size, _TWO_LAYERS)

        assert bool(problems) is fails

    def test_fully_test_on_a_small_example_order_is_offered(self):
        assert limits.electrical_test_problems("example", Size(5, 5), _TWO_LAYERS) == []

    def test_random_test_on_a_batch_order_is_offered(self):
        s = _TWO_LAYERS | {"pcb.electrical_test": _RANDOM}

        assert limits.electrical_test_problems("batch", Size(100, 100), s) == []

    def test_small_four_layer_batch_order_is_offered_fully_test(self):
        s = _TWO_LAYERS | {"pcb.layers": 4}

        assert limits.electrical_test_problems("batch", Size(10, 10), s) == []

    def test_fully_test_on_a_small_one_layer_batch_order_names_not_test(self):
        assert _problems("batch", _SMALL, layers=1) == [
            f'pcb.electrical_test: "{_FULLY}" is not offered for 1-layer boards '
            'with a side under 20 mm when JLCPCB quotes the order as "batch"; '
            'the board is 50 x 19.9 mm; set "Not Test"'
        ]

    @pytest.mark.parametrize("test", [_NOT_TEST, _RANDOM])
    def test_small_one_layer_batch_order_is_offered_the_other_tests(self, test):
        assert _problems("batch", _SMALL, layers=1, electrical_test=test) == []

    @pytest.mark.parametrize("test", [_NOT_TEST, _RANDOM, _FULLY])
    @pytest.mark.parametrize(
        ("order_type", "size"), [("example", _SMALL), ("batch", Size(20, 20))]
    )
    def test_one_layer_order_is_offered_every_test(self, test, order_type, size):
        assert _problems(order_type, size, layers=1, electrical_test=test) == []

    def test_test_the_form_leaves_that_the_config_rules_out_names_the_others(
        self,
    ):
        assert _problems("batch", _SMALL, layers=1, color="Purple") == [
            f'pcb.electrical_test: "{_FULLY}" is not offered for 1-layer boards '
            'with a side under 20 mm when JLCPCB quotes the order as "batch"; '
            'the board is 50 x 19.9 mm; "Not Test", which the form leaves for '
            'this order, is not offered with pcb.color "Purple"; state one of: '
            f'"{_RANDOM}"'
        ]

    def test_option_that_rules_out_every_test_the_form_leaves_is_named(self):
        assert _problems(
            "batch", _SMALL, layers=1, castellated_holes=True, color="Purple"
        ) == [
            'pcb.color: "Purple" rules out "Not Test", the only electrical test '
            "the form leaves this order; choose another"
        ]

    def test_random_test_on_a_small_castellated_batch_order_is_the_forms(self):
        assert (
            _problems("batch", _SMALL, castellated_holes=True, electrical_test=_RANDOM)
            == []
        )

    def test_fully_test_on_a_small_castellated_batch_order_names_random_test(
        self,
    ):
        assert _problems("batch", _SMALL, castellated_holes=True) == [
            f'pcb.electrical_test: "{_FULLY}" is not offered for 2-layer boards '
            'with a side under 20 mm when JLCPCB quotes the order as "batch"; '
            f'the board is 50 x 19.9 mm; set "{_RANDOM}"'
        ]

    def test_random_test_with_castellated_holes_names_fully_test(self):
        # The Random Test button is disabled with castellated holes (~41688).
        assert _problems(
            "batch", Size(20, 20), castellated_holes=True, electrical_test=_RANDOM
        ) == [
            f'pcb.electrical_test: "{_RANDOM}" is not offered with '
            f'pcb.castellated_holes true; set "{_FULLY}"'
        ]

    def test_random_test_on_a_two_layer_example_order_names_fully_test(self):
        assert _problems("example", _SMALL, electrical_test=_RANDOM) == [
            f'pcb.electrical_test: "{_RANDOM}" is not offered for 2-layer boards '
            f'when JLCPCB quotes the order as "example"; set "{_FULLY}"'
        ]
