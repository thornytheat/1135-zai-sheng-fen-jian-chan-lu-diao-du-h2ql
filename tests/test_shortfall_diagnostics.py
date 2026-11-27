from math import inf, nan

from sortyield.material_recovery.shortfall.diagnostics import (
    GROUP,
    MEASURE,
    MODE,
    REFERENCE,
    THRESHOLD,
    report,
    summarize,
)


def observations(values, line="光选线"):
    return [
        {REFERENCE: f"凭证-{index}", GROUP: line, MEASURE: value}
        for index, value in enumerate(values)
    ]


def test_empty_stage_has_explicit_zero_counts():
    result = report({"records": []})
    assert result["有效"] == 0
    assert result["未知"] == 0
    assert result["明细"] == []


def test_non_numeric_gap_is_unknown_not_zero():
    result = report({"records": observations([None, inf, nan, True, "6"])})
    assert result["有效"] == 0 and result["未知"] == 5
    assert result["明细"][0]["median"] is None


def test_zero_gap_is_normal_strictly_above_threshold_flags_risk():
    # 等于阈值（0）的记录保持正常，只有真正少产（>0）才命中
    cohort = summarize(observations([0, THRESHOLD, 40]))[0]
    assert cohort.median == 0
    assert cohort.at_risk == 1
    assert cohort.critical_references == ("凭证-2",)
    assert MODE == "high"


def test_permutation_preserves_counts_and_order():
    source = observations([10, 0, 30], "光选线") + observations(
        [20, None, 5], "涡电流线"
    )
    initial = summarize(source)
    assert len(initial) == 2
    assert sum(row.observations for row in initial) == 5
    assert summarize(list(reversed(source))) == initial


def test_missing_group_keeps_original_evidence():
    row = {MEASURE: 12, REFERENCE: "已知料批"}
    result = summarize([row])[0]
    assert result.cohort == "未分组" and result.total == 12


def test_report_conservation_across_groups():
    stage = {"records": observations([10, 20], "光选线") + observations([None], "涡电流线")}
    result = report(stage)
    assert result["有效"] + result["未知"] == len(stage["records"])
    assert result["关注"] == 2
