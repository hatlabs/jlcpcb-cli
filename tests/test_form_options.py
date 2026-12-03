"""Tests for the order form's option table."""

import copy

import pytest

from jlcpcb_cli.core.form_options import (
    ADVANCED,
    ADVANCED_KEYS,
    OPTIONS,
    READBACK,
    REMARKS,
    SERVICES,
    STORED_ADVANCED,
    AssemblyQuantity,
    AssemblyRemark,
    Choices,
    Count,
    DesignCount,
    Listed,
    MinViaHole,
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
        by_choice = option.choice_default
        defaults = [option.default, by_choice.value if by_choice else None]
        for default in [d for d in defaults if d is not None]:
            assert not option.changes_board, option.key
            parsed = option.values.parse(default, {})
            assert parsed == default, option.key


def test_conditions_depend_only_on_earlier_options():
    seen: set[str] = set()
    for option in OPTIONS:
        if option.when:
            assert set(option.when.depends_on) <= seen, option.key
        if option.choice_default:
            assert option.choice_default.key in seen, option.key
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


def _entry(code: str, name: str, label: str) -> dict:
    return {
        "serviceConfigCode": code,
        "serviceConfigName": "",
        "serviceConfigShow": "",
        "configOptionName": name,
        "configOptionShow": label,
    }


_BOT = _entry("BOT", "普锣±0.2mm", "±0.2mm(Regular)")
_FINAL = _entry("IR", "成品检验报告", "Final Inspection Report")
_ROHS = _entry("IR", "ROHS测试报告", "ROHS Test Report")
# The request's services by code, and the read-back's as JLCPCB stores
# them: with the fee, and the code as the service list writes it.
_SENT_SERVICES = {**_SENT, SERVICES: {"BOT": [_BOT], "IR": [_FINAL, _ROHS]}}
_STORED_SERVICES = {
    **_STORED,
    SERVICES: [
        {**_BOT, "serviceFee": 0.0, "configOptionAccessId": None},
        {**_FINAL, "serviceFee": 0.0, "configOptionAccessId": None},
        {**_ROHS, "serviceFee": 0.0, "configOptionAccessId": None},
    ],
}


def _stored_services(*entries: dict) -> dict:
    return {**_STORED, SERVICES: list(entries)}


def _element(code: str, child: str, label: str, **remark: str) -> dict:
    """A PCBA advanced element as the draft sends it, trimmed."""
    return {
        "serviceItemCode": code,
        "serviceItemNameEn": "",
        "childNames": [],
        "childCode": child,
        "childNameEn": label,
        "illustrationFlag": bool(remark),
        **remark,
    }


def _kept(element: dict, **fields) -> dict:
    """The read-back's entry of an element, as JLCPCB stores it."""
    return {
        "serviceItemCode": element["serviceItemCode"],
        "serviceItemNameEn": element["serviceItemNameEn"],
        "childCode": element["childCode"],
        "childNameEn": element["childNameEn"],
        "personalRemark": element.get("personalRemark"),
        "fileName": "",
    } | fields


_CLEANING = _element("S02", "O1", "No")
_ASSEMBLY = _element("S07", "O2", "Yes", personalRemark="Hand-solder J1 last")
_SENT_ADVANCED = {**_SENT, ADVANCED: {"S02": _CLEANING, "S07": _ASSEMBLY}}


def _stored_advanced(*entries: dict) -> dict:
    return {**_STORED, STORED_ADVANCED: list(entries)}


def _choice(child: str, label: str, remark: str | None = None) -> dict:
    return {"childNameEn": label, "childCode": child, "personalRemark": remark}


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

    def test_services_stored_as_sent_match(self):
        check = compare_readback(_SENT_SERVICES, _STORED_SERVICES)

        assert check.mismatches == ()
        assert check.unknown == ()
        assert check.unverified == ()
        assert check.absent_sections == ()
        assert check.unsent == ()

    def test_service_stored_with_another_option_is_a_mismatch(self):
        precise = _entry("BOT", "精锣±0.1mm", "±0.1mm(Precision)")

        check = compare_readback(
            _SENT_SERVICES, _stored_services(precise, _FINAL, _ROHS)
        )

        assert check.mismatches == (
            Mismatch(
                "orderServiceAddCartVos.BOT",
                ["±0.2mm(Regular)"],
                ["普锣±0.2mm"],
                ["精锣±0.1mm"],
            ),
        )

    def test_service_is_compared_on_its_option_name(self):
        relabelled = {**_BOT, "configOptionShow": "Regular"}

        check = compare_readback(
            _SENT_SERVICES, _stored_services(relabelled, _FINAL, _ROHS)
        )

        assert check.mismatches == ()

    def test_inspection_reports_compare_as_a_set(self):
        assert (
            compare_readback(_SENT_SERVICES, _stored_services(_ROHS, _BOT, _FINAL))
            .mismatches
            == ()
        )
        assert [
            m.field
            for m in compare_readback(
                _SENT_SERVICES, _stored_services(_BOT, _FINAL)
            ).mismatches
        ] == ["orderServiceAddCartVos.IR"]

    def test_stored_code_is_read_in_capitals(self):
        lower = {**_BOT, "serviceConfigCode": "bot"}

        check = compare_readback(_SENT_SERVICES, _stored_services(lower, _FINAL, _ROHS))

        assert (check.mismatches, check.unverified, check.unsent) == ((), (), ())

    def test_service_missing_from_the_read_back_is_unverified(self):
        check = compare_readback(_SENT_SERVICES, _stored_services(_FINAL, _ROHS))

        assert check.unverified == ("orderServiceAddCartVos.BOT",)
        assert check.mismatches == ()

    def test_stored_service_that_was_not_sent_is_unsent(self):
        extra = _entry("PK_BOX", "JLCPCB盒子", "With JLCPCB logo")

        check = compare_readback(
            _SENT_SERVICES, _stored_services(_BOT, _FINAL, _ROHS, extra)
        )

        assert check.unsent == ("orderServiceAddCartVos.PK_BOX",)
        assert check.unknown == ()
        assert check.mismatches == ()

    @pytest.mark.parametrize("stored", [None, "missing"])
    def test_absent_or_null_services_count_as_an_absent_section(self, stored):
        read_back = _stored()
        if stored is None:
            read_back[SERVICES] = None

        check = compare_readback(_SENT_SERVICES, read_back)

        assert check.absent_sections == (SERVICES,)
        assert check.unverified == ()

    def test_services_that_were_not_sent_are_not_compared(self):
        check = compare_readback(_SENT, _STORED_SERVICES)

        assert (check.absent_sections, check.unsent, check.unknown) == ((), (), ())

    def test_advanced_items_stored_as_sent_match(self):
        check = compare_readback(
            _SENT_ADVANCED, _stored_advanced(_kept(_CLEANING), _kept(_ASSEMBLY))
        )

        assert check.mismatches == ()
        assert check.unknown == ()
        assert check.unverified == ()
        assert check.absent_sections == ()
        assert check.unsent == ()

    def test_advanced_item_stored_at_another_child_is_a_mismatch(self):
        dry_ice = _kept(_CLEANING, childCode="O2", childNameEn="Dry-ice cleaning")

        check = compare_readback(
            _SENT_ADVANCED, _stored_advanced(dry_ice, _kept(_ASSEMBLY))
        )

        assert check.mismatches == (
            Mismatch(
                "smtPersonalService.S02",
                _choice("O1", "No"),
                _choice("O1", "No"),
                _choice("O2", "Dry-ice cleaning"),
            ),
        )

    def test_advanced_item_stored_with_another_remark_is_a_mismatch(self):
        other = _kept(_ASSEMBLY, personalRemark="Hand-solder J1")

        check = compare_readback(
            _SENT_ADVANCED, _stored_advanced(_kept(_CLEANING), other)
        )

        assert [m.field for m in check.mismatches] == ["smtPersonalService.S07"]
        assert check.mismatches[0].stored == _choice("O2", "Yes", "Hand-solder J1")

    def test_advanced_item_is_compared_on_its_child_code(self):
        relabelled = _kept(_CLEANING, childNameEn="None")

        check = compare_readback(
            _SENT_ADVANCED, _stored_advanced(relabelled, _kept(_ASSEMBLY))
        )

        assert check.mismatches == ()

    def test_empty_stored_remark_is_no_remark(self):
        blank = _kept(_CLEANING, personalRemark="")

        check = compare_readback(
            _SENT_ADVANCED, _stored_advanced(blank, _kept(_ASSEMBLY))
        )

        assert check.mismatches == ()

    def test_advanced_item_missing_from_the_read_back_is_unverified(self):
        check = compare_readback(_SENT_ADVANCED, _stored_advanced(_kept(_ASSEMBLY)))

        assert check.unverified == ("smtPersonalService.S02",)
        assert check.mismatches == ()

    def test_stored_advanced_item_that_was_not_sent_is_unsent(self):
        nitrogen = _kept(_element("S19", "01", "No"))

        check = compare_readback(
            _SENT_ADVANCED,
            _stored_advanced(_kept(_CLEANING), _kept(_ASSEMBLY), nitrogen),
        )

        assert check.unsent == ("smtPersonalService.S19",)
        assert check.unknown == ()

    @pytest.mark.parametrize("stored", [None, "missing"])
    def test_absent_or_null_advanced_items_count_as_an_absent_section(
        self, stored
    ):
        read_back = _stored()
        if stored is None:
            read_back[STORED_ADVANCED] = None

        check = compare_readback(_SENT_ADVANCED, read_back)

        assert check.absent_sections == (STORED_ADVANCED,)
        assert check.unverified == ()

    def test_advanced_items_that_were_not_sent_are_not_compared(self):
        check = compare_readback(_SENT, _stored_advanced(_kept(_CLEANING)))

        assert (check.absent_sections, check.unsent, check.unknown) == ((), (), ())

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

    def test_via_flags_missing_from_the_read_back_are_not_compared(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"].update(
            advancedOptionsDisabled1=True, advancedOptionsDisabled2=True
        )

        check = compare_readback(sent, _STORED)

        assert (check.mismatches, check.unknown, check.unverified) == ((), (), ())

    def test_via_flag_the_read_back_carries_is_compared(self):
        sent = copy.deepcopy(_SENT)
        sent["pcbGoods"]["advancedOptionsDisabled1"] = True
        stored = _stored()
        stored["pcbGoods"]["advancedOptionsDisabled1"] = False

        check = compare_readback(sent, stored)

        assert check.mismatches == (
            Mismatch("pcbGoods.advancedOptionsDisabled1", True, True, False),
        )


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
    elif isinstance(values, MinViaHole):
        for label in values.labels.by_value:
            fields |= set(values.encode(label, {"pcb.layers": 2}))
    elif isinstance(values, Listed):
        fields |= set(values.encode(values.example, {}))
    elif isinstance(values, AssemblyRemark):
        fields |= set(values.encode("a remark", {}))
    else:
        pytest.fail(f"{option.key}: no fields known for {type(values).__name__}")
    if option.when:
        fields |= set(option.when.otherwise)
    return fields


# Fields an option sets that no recorded read-back returns; the option is
# checked through the service it also sends.
_NOT_READ_BACK = {
    "pcbGoods.advancedOptionsDisabled1",
    "pcbGoods.advancedOptionsDisabled2",
}


def test_every_option_is_checked_by_the_read_back():
    checked = {
        readback.sent
        for readback in READBACK.values()
        if readback.stored in (Stored.ECHOED, Stored.RECODED) and readback.sent
    }
    for option in OPTIONS:
        # READBACK holds no services or PCBA advanced items.
        fields = {
            f
            for f in _option_fields(option)
            if not f.startswith((SERVICES, ADVANCED, REMARKS))
            and f not in _NOT_READ_BACK
        }
        if not fields:
            continue
        assert any(
            sent == f or sent.startswith(f + ".") for f in fields for sent in checked
        ), option.key


def test_every_service_an_option_sends_is_checked_by_the_read_back():
    for option in OPTIONS:
        for path in _option_fields(option):
            code = path.removeprefix(f"{SERVICES}.")
            if code == path:
                continue
            sent = {SERVICES: {code: [_entry(code, "a", "A")]}}
            stored = {SERVICES: [_entry(code, "b", "B")]}

            assert [m.field for m in compare_readback(sent, stored).mismatches] == [
                path
            ], option.key


def test_every_advanced_item_an_option_sends_is_checked_by_the_read_back():
    for code, key in ADVANCED_KEYS.items():
        sent = {ADVANCED: {code: _element(code, "O1", "No")}}
        stored = {STORED_ADVANCED: [_kept(_element(code, "O2", "Yes"))]}

        assert [m.field for m in compare_readback(sent, stored).mismatches] == [
            f"{STORED_ADVANCED}.{code}"
        ], key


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


def test_flatten_readback_groups_the_services_by_code_in_capitals():
    mvhc = _entry("mvhc", "0.3mm(免费)(外径0.4/0.45)", "0.3mm/(0.4/0.45mm)")

    fields = flatten_readback(_stored_services(mvhc, _FINAL, _ROHS))

    assert fields["orderServiceAddCartVos.MVHC"] == [mvhc]
    assert fields["orderServiceAddCartVos.IR"] == [_FINAL, _ROHS]


def test_flatten_readback_names_the_advanced_items_by_code():
    fields = flatten_readback(_stored_advanced(_kept(_CLEANING), _kept(_ASSEMBLY)))

    assert fields["smtPersonalService.S02"] == _kept(_CLEANING)
    assert fields["smtPersonalService.S07"] == _kept(_ASSEMBLY)


def test_flatten_readback_keeps_an_object_the_table_lists_whole():
    editor = {"pcbProcessEditorOutputResultDTO": {}, "shopCartPcbUlInfoDTO": {}}
    stored = copy.deepcopy(_STORED)
    stored["pcbGoods"]["shopCartPcbProcessEditorInfo"] = editor

    fields = flatten_readback(stored)

    assert fields["pcbGoods.shopCartPcbProcessEditorInfo"] == editor
    assert compare_readback(_SENT, stored).unknown == ()
