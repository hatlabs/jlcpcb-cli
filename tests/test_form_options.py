"""Tests for the order form's option table."""

import copy

import pytest

from jlcpcb_cli.core.form_options import (
    OPTIONS,
    READBACK,
    SERVICES,
    AssemblyQuantity,
    Choices,
    Count,
    DesignCount,
    Mismatch,
    PcbQuantity,
    Reports,
    Stored,
    Text,
    compare_readback,
    flatten_readback,
    outer_copper_weights,
    via_coverings,
)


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
    assert via_coverings(layers, thickness, 1.0) == offered


@pytest.mark.parametrize("copper", [2.5, 3.5, 4.5])
def test_heavy_copper_leaves_no_capped_via_covering(copper):
    assert via_coverings(2, 1.6, copper) == ("Tented", "Untented", "Plugged")


def test_two_oz_copper_keeps_the_capped_via_covering():
    assert "Epoxy Filled & Capped" in via_coverings(2, 1.6, 2.0)


@pytest.mark.parametrize(
    ("layers", "thickness", "offered"),
    [
        (1, 1.6, (1.0,)),
        (2, 0.4, (1.0,)),
        (2, 0.6, (1.0, 3.5, 4.5)),
        (2, 1.2, (1.0, 2.0, 3.5, 4.5)),
        (2, 1.6, (1.0, 2.0, 2.5, 3.5, 4.5)),
        (2, 2.0, (1.0, 2.0, 3.5, 4.5)),
        (2, 2.4, (1.0, 2.0)),
        (4, 1.6, (1.0, 2.0)),
        (6, 1.6, (1.0, 2.0)),
    ],
)
def test_outer_copper_weights_follow_the_form_by_stack_up(
    layers, thickness, offered
):
    assert outer_copper_weights(layers, thickness) == offered


def test_option_keys_are_unique():
    keys = [option.key for option in OPTIONS]

    assert len(keys) == len(set(keys))


def test_only_options_that_keep_the_board_have_a_default():
    for option in OPTIONS:
        if option.default is not None:
            assert not option.changes_board, option.key
            parsed = option.values.parse(option.default, {})
            assert parsed == option.default, option.key


def test_conditions_depend_only_on_earlier_options():
    seen: set[str] = set()
    for option in OPTIONS:
        if option.when:
            assert set(option.when.depends_on) <= seen, option.key
        seen.add(option.key)


# A subset of the accepted HALSPA submission and its read-back, with the
# identifiers replaced.
_SENT = {
    "pcbGoods": {
        "fileAccessId": "file-1",
        "stencilLayer": 4,
        "stencilPly": "1.6",
        "stencilCounts": 5,
        "adornColor": "Green",
        "cuprumThickness": 1,
        "testProduct": 2,
        "goldFingerBevel": 0,
        "adornBestrow": 3,
        "isAddCustomerCode": "no",
        "goodsType": 4,
        "orderType": "example",
        "agreeShrinkHole": False,
        "technicsSize": None,
        "markOnPcb": {"markOnPcbType": 1},
        "achieveDate": 72,
    },
    "smtGoodsParam": {
        "pasteNumber": 5,
        "patchLocation": "TB",
        "confirmFile": False,
    },
}
_STORED = {
    "pcbGoods": {
        "pcbGoodsAccessId": "goods-1",
        "fileAccessId": "file-1",
        "stencilLayer": 4,
        "stencilPly": 1.6,
        "stencilCounts": 5,
        "adornColor": "Green",
        "cuprumThickness": 1.0,
        "testProduct": "2",
        "goldFingerBevel": "0",
        "adornBestrow": "\u8fc7\u5b54\u585e\u6cb9",
        "isAddCustomerCode": "nocode",
        "goodsType": 1,
        "agreeShrinkHole": None,
        "technicsSize": 0.0,
        "markOnPcb": {"markOnPcbType": 1, "serialQrCodeConfig": None},
    },
    "smtGoodsCache": {
        "smtGoodsCacheAccessId": "cache-1",
        "relevanceFileAccessId": "file-1",
        "allPatchNum": 5,
        "patchLocation": "TB",
        "confirmFile": False,
        "pcbAchieveTime": 72,
    },
}


def _stored() -> dict:
    return copy.deepcopy(_STORED)


class TestCompareReadback:
    def test_halspa_read_back_matches_what_was_sent(self):
        check = compare_readback(_SENT, _STORED)

        assert check.mismatches == ()
        assert check.unknown == ()
        assert check.unverified == ()
        assert check.absent_sections == ()

    def test_account_fields_are_not_unknown(self):
        stored = _stored()
        for section in ("pcbGoods", "smtGoodsCache"):
            stored[section]["customerId"] = 900001
            stored[section]["customerCode"] = "customer-1"

        assert compare_readback(_SENT, stored).unknown == ()

    def test_changed_option_is_a_mismatch(self):
        stored = _stored()
        stored["pcbGoods"]["adornColor"] = "Black"

        check = compare_readback(_SENT, stored)

        assert check.mismatches == (
            Mismatch("pcbGoods.adornColor", "Green", "Green", "Black"),
        )

    def test_number_and_its_text_are_the_same_value(self):
        stored = _stored()
        stored["pcbGoods"]["stencilPly"] = "1.60"

        assert compare_readback(_SENT, stored).mismatches == ()

    def test_boolean_is_not_a_number(self):
        stored = _stored()
        stored["smtGoodsCache"]["confirmFile"] = 0

        check = compare_readback(_SENT, stored)

        assert [m.field for m in check.mismatches] == ["smtGoodsCache.confirmFile"]

    def test_recoded_value_is_compared_with_jlcpcbs_code(self):
        stored = _stored()
        stored["pcbGoods"]["adornBestrow"] = "other"

        check = compare_readback(_SENT, stored)

        assert check.mismatches == (
            Mismatch(
                "pcbGoods.adornBestrow", 3, "\u8fc7\u5b54\u585e\u6cb9", "other"
            ),
        )

    @pytest.mark.parametrize(
        ("value", "code"),
        [
            (1, "过孔盖油"),
            (2, "过孔开窗"),
            (3, "过孔塞油"),
            (4, "过孔塞树脂"),
            (5, "过孔塞铜浆"),
        ],
    )
    def test_via_covering_is_compared_with_its_stored_code(self, value, code):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["adornBestrow"] = value
        stored = _stored()
        stored["pcbGoods"]["adornBestrow"] = code

        check = compare_readback(sent, stored)

        assert check.mismatches == ()
        assert check.unverified == ()


    # efabb (~16714) reads a stored goodsType of 1 as an example order and
    # any other as a batch order; the drafts of 2026-12-06 stored 1 and 0.
    @pytest.mark.parametrize(("order_type", "code"), [("example", 1), ("batch", 0)])
    def test_goods_type_is_compared_with_the_order_types_code(self, order_type, code):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["orderType"] = order_type
        stored = _stored()
        stored["pcbGoods"]["goodsType"] = code

        check = compare_readback(sent, stored)

        assert check.mismatches == ()
        assert check.unverified == ()

    def test_goods_type_of_the_other_order_type_is_a_mismatch(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["orderType"] = "batch"

        check = compare_readback(sent, _stored())

        assert check.mismatches == (Mismatch("pcbGoods.goodsType", "batch", 0, 1),)
    def test_heavy_copper_stored_as_sent_matches(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["cuprumThickness"] = 2.5
        stored = _stored()
        stored["pcbGoods"]["cuprumThickness"] = 2.5

        assert compare_readback(sent, stored).mismatches == ()

    def test_heavy_copper_stored_as_another_weight_is_a_mismatch(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["cuprumThickness"] = 2.5
        stored = _stored()
        stored["pcbGoods"]["cuprumThickness"] = 2.0

        check = compare_readback(sent, stored)

        assert check.mismatches == (
            Mismatch("pcbGoods.cuprumThickness", 2.5, 2.5, 2.0),
        )

    def test_value_without_a_known_code_is_unverified(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["adornBestrow"] = 6

        check = compare_readback(sent, _STORED)

        assert check.mismatches == ()
        assert check.unverified == ("pcbGoods.adornBestrow",)

    def test_field_that_comes_back_null_may_also_echo(self):
        stored = _stored()
        stored["pcbGoods"]["agreeShrinkHole"] = False

        assert compare_readback(_SENT, stored).mismatches == ()

    def test_field_that_comes_back_null_must_not_change(self):
        stored = _stored()
        stored["pcbGoods"]["agreeShrinkHole"] = True

        check = compare_readback(_SENT, stored)

        assert [m.field for m in check.mismatches] == ["pcbGoods.agreeShrinkHole"]

    def test_fields_jlcpcb_fills_in_are_not_compared(self):
        stored = _stored()
        stored["pcbGoods"]["technicsSize"] = 5.0
        stored["pcbGoods"]["pcbGoodsAccessId"] = "goods-2"

        assert compare_readback(_SENT, stored).mismatches == ()

    def test_unknown_stored_field_is_named(self):
        stored = _stored()
        stored["pcbGoods"]["newOption"] = "x"
        stored["smtGoodsCache"]["otherOption"] = None

        check = compare_readback(_SENT, stored)

        assert check.unknown == ("pcbGoods.newOption", "smtGoodsCache.otherOption")

    def test_nested_field_is_compared(self):
        stored = _stored()
        stored["pcbGoods"]["markOnPcb"]["markOnPcbType"] = 4

        check = compare_readback(_SENT, stored)

        assert [m.field for m in check.mismatches] == [
            "pcbGoods.markOnPcb.markOnPcbType"
        ]

    def test_assembly_fields_come_back_in_the_smt_cache(self):
        stored = _stored()
        stored["smtGoodsCache"]["allPatchNum"] = 2

        check = compare_readback(_SENT, stored)

        assert check.mismatches == (
            Mismatch("smtGoodsCache.allPatchNum", 5, 5, 2),
        )

    def test_build_time_comes_back_in_the_smt_cache(self):
        stored = _stored()
        stored["smtGoodsCache"]["pcbAchieveTime"] = 48

        check = compare_readback(_SENT, stored)

        assert [m.field for m in check.mismatches] == ["smtGoodsCache.pcbAchieveTime"]

    def test_option_missing_from_the_read_back_is_unverified(self):
        stored = _stored()
        del stored["pcbGoods"]["adornColor"]

        assert compare_readback(_SENT, stored).unverified == ("pcbGoods.adornColor",)

    def test_absent_section_is_reported_as_a_whole(self):
        stored = _stored()
        del stored["smtGoodsCache"]

        check = compare_readback(_SENT, stored)

        assert check.absent_sections == ("smtGoodsCache",)
        assert check.unverified == ()
        assert check.mismatches == ()

    def test_null_section_counts_as_absent(self):
        stored = _stored()
        stored["smtGoodsCache"] = None

        check = compare_readback(_SENT, stored)

        assert check.absent_sections == ("smtGoodsCache",)
        assert check.unknown == ()
        assert check.unverified == ()

    def test_empty_read_back_is_not_a_match(self):
        check = compare_readback(_SENT, {})

        assert check.absent_sections == ("pcbGoods", "smtGoodsCache")

    def test_section_that_was_not_sent_is_not_missed(self):
        sent = {"pcbGoods": _SENT["pcbGoods"]}
        stored = _stored()
        del stored["smtGoodsCache"]

        assert compare_readback(sent, stored).absent_sections == ()

    def test_stored_field_whose_sent_field_is_absent_is_unverified(self):
        sent = copy.deepcopy(_SENT)
        del sent["pcbGoods"]["adornColor"]

        assert compare_readback(sent, _STORED).unverified == ("pcbGoods.adornColor",)

    def test_layer_sequence_missing_from_the_read_back_is_not_compared(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["laminationLevels"] = ["gerber\\a.gtl", "gerber\\b.gbl"]

        check = compare_readback(sent, _STORED)

        assert (check.mismatches, check.unknown, check.unverified) == ((), (), ())

    def test_layer_sequence_the_read_back_carries_is_compared(self):
        sent = copy.deepcopy(_SENT)
        sequence = ["gerber\\a.gtl", "gerber\\b.g1", "gerber\\c.g2", "gerber\\d.gbl"]
        sent["pcbGoods"]["laminationLevels"] = sequence
        stored = _stored()
        stored["pcbGoods"]["laminationLevels"] = sequence[::-1]

        check = compare_readback(sent, stored)

        assert check.mismatches == (
            Mismatch("pcbGoods.laminationLevels", sequence, sequence, sequence[::-1]),
        )

    def test_null_layer_sequence_is_not_compared(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["laminationLevels"] = ["gerber\\a.gtl", "gerber\\b.gbl"]
        stored = _stored()
        stored["pcbGoods"]["laminationLevels"] = None

        check = compare_readback(sent, stored)

        assert (check.mismatches, check.unknown, check.unverified) == ((), (), ())

    def test_layer_sequence_stored_as_sent_matches(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["laminationLevels"] = ["gerber\\a.gtl", "gerber\\b.gbl"]
        stored = _stored()
        stored["pcbGoods"]["laminationLevels"] = ["gerber\\a.gtl", "gerber\\b.gbl"]

        check = compare_readback(sent, stored)

        assert (check.mismatches, check.unknown, check.unverified) == ((), (), ())


def _option_fields(option) -> set[str]:
    values = option.values
    fields: set[str] = set()
    if isinstance(values, Choices):
        for choice in values.by_value.values():
            fields |= set(choice)
    elif isinstance(values, Count):
        fields.add(f"pcbGoods.{values.name}")
    elif isinstance(values, DesignCount | PcbQuantity):
        fields |= set(values.encode(1, {}))
    elif isinstance(values, Text):
        fields |= set(values.fields)
    elif isinstance(values, AssemblyQuantity):
        fields.add("smtGoodsParam.pasteNumber")
    elif isinstance(values, Reports):
        fields |= set(values.encode((), {}))
    else:
        pytest.fail(f"{option.key}: no fields known for {type(values).__name__}")
    if option.when:
        fields |= set(option.when.otherwise)
    return fields


def test_every_option_is_checked_by_the_read_back():
    checked = {
        readback.sent
        for readback in READBACK.values()
        if readback.stored in (Stored.ECHOED, Stored.RECODED) and readback.sent
    }
    for option in OPTIONS:
        # READBACK holds no services.
        fields = {f for f in _option_fields(option) if not f.startswith(SERVICES)}
        if not fields:
            continue
        assert any(
            sent == f or sent.startswith(f + ".") for f in fields for sent in checked
        ), option.key


def test_every_recoded_value_an_option_sends_has_a_code():
    for path, readback in READBACK.items():
        if readback.stored is not Stored.RECODED or readback.sent is None:
            continue
        for option in OPTIONS:
            if not isinstance(option.values, Choices):
                continue
            for fields in option.values.by_value.values():
                if readback.sent in fields:
                    assert fields[readback.sent] in readback.recoding, (
                        option.key,
                        path,
                    )


def test_flatten_readback_names_the_stored_fields_by_path():
    stored = {
        "pcbGoods": {"adornColor": "Green", "markOnPcb": {"markOnPcbType": 1}},
        "smtGoodsCache": None,
        "bomFileData": {"bomFileNo": "bom-1"},
    }

    assert flatten_readback(stored) == {
        "pcbGoods.adornColor": "Green",
        "pcbGoods.markOnPcb.markOnPcbType": 1,
    }


def test_flatten_readback_keeps_an_object_the_table_lists_whole():
    editor = {"pcbProcessEditorOutputResultDTO": {}, "shopCartPcbUlInfoDTO": {}}
    stored = copy.deepcopy(_STORED)
    stored["pcbGoods"]["shopCartPcbProcessEditorInfo"] = editor

    fields = flatten_readback(stored)

    assert fields["pcbGoods.shopCartPcbProcessEditorInfo"] == editor
    assert compare_readback(_SENT, stored).unknown == ()
