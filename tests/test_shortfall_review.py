from datetime import date, datetime, timedelta, timezone

import pytest

from sortyield.material_recovery.shortfall.contracts import (
    ExclusionReason,
    ReceiptState,
)
from sortyield.material_recovery.shortfall.engine import (
    MIN_HISTORY,
    WINDOW_DAYS,
    assess,
    review,
    select_candidates,
    settle,
    workday_window,
)

CUT = datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc)
DAY = date(2026, 11, 20)


def receipt(**changes):
    base = {
        "receipt": "R-1",
        "lot": "P-1",
        "line": "光选线",
        "material": "PET",
        "workday": DAY.isoformat(),
        "input_kg": "1000",
        "output_kg": "760",
        "unit": "kg",
        "closed": (DAY + timedelta(days=1)).isoformat(),
        "recorded": (DAY + timedelta(days=1)).isoformat() + "T02:00:00+00:00",
        "edition": "1",
        "layers": "上|中|下",
    }
    base.update(changes)
    return base


def history(line="光选线", material="PET", days=9, rate=0.80, start=None):
    start = start or DAY - timedelta(days=days + 2)
    rows = []
    for index in range(days):
        workday = start + timedelta(days=index)
        rows.append(
            receipt(
                receipt=f"H-{line}-{index}",
                lot=f"LH-{line}-{material}-{index}",
                line=line,
                material=material,
                workday=workday.isoformat(),
                output_kg=str(int(1000 * rate)),
                closed=(workday + timedelta(days=1)).isoformat(),
                recorded=(workday + timedelta(days=1)).isoformat()
                + "T02:00:00+00:00",
            )
        )
    return rows


def current(lot, workday, output, **changes):
    base = receipt(
        receipt=f"R-{lot}",
        lot=lot,
        workday=workday.isoformat(),
        output_kg=str(output),
        closed=(workday + timedelta(days=1)).isoformat(),
        recorded=(workday + timedelta(days=1)).isoformat() + "T02:00:00+00:00",
    )
    base.update(changes)
    return base


def test_late_actual_yield_only_enters_next_review():
    # 晚到的实产记录不进本次复核，料批登记为晚到
    late = current(
        "P-9", DAY, 700, recorded="2026-11-25T05:00:00+00:00"
    )
    settled = settle([late], CUT)
    assert settled.lots == ()
    assert settled.decisions == (("R-P-9", ReceiptState.LATE),)
    assert settled.late_lots == ("P-9",)


def test_duplicate_receipt_enters_once():
    row = current("P-1", DAY, 760)
    settled = settle([row, dict(row)], CUT)
    assert len(settled.lots) == 1 and settled.lots[0].receipts == 1
    assert ("R-P-1", ReceiptState.DUPLICATE) in settled.decisions


def test_same_edition_conflict_quarantines_whole_lot():
    # 同版异值：整批隔离并在评估中以磅单冲突排除，不算少产
    rows = [
        current("P-8", DAY, 620, receipt="R-8"),
        current("P-8", DAY, 690, receipt="R-8"),
    ]
    settled = settle(rows, CUT)
    assert ("R-8", ReceiptState.AMBIGUOUS) in settled.decisions
    assert "P-8" in settled.conflict_lots
    assessments = assess(settled.lots, [], workday_window(settled.lots), CUT,
                         settled.conflict_lots)
    result = next(row for row in assessments if row.lot == "P-8")
    assert result.eligible is False
    assert result.exclusion == ExclusionReason.CONFLICT.value


def test_corrupt_receipt_is_rejected():
    settled = settle([receipt(unit="lb")], CUT)
    assert settled.lots == ()
    assert settled.decisions == (("R-1", ReceiptState.CORRUPT),)


def test_conflict_receipt_never_merges_its_weight_into_lot():
    # 同料批一张正常 + 同版冲突两张：冲突重量不得并入，整批排除
    rows = [
        current("P-1", DAY, 760, receipt="R-OK"),
        current("P-1", DAY, 700, receipt="R-9"),
        current("P-1", DAY, 720, receipt="R-9"),
    ]
    settled = settle(rows, CUT)
    assert "P-1" in settled.conflict_lots
    lot = next(row for row in settled.lots if row.lot == "P-1")
    assert lot.receipts == 0  # 占位料批不承载有效回单重量
    assessments = assess(
        settled.lots, [], workday_window(settled.lots), CUT, settled.conflict_lots
    )
    assert assessments[0].exclusion == ExclusionReason.CONFLICT.value
    assert ("R-OK", ReceiptState.ACCEPTED) in settled.decisions
    assert ("R-9", ReceiptState.AMBIGUOUS) in settled.decisions


def test_tonne_and_kg_reduce_to_same_integer_kg():
    # 与称重归批 TRAP-15 同口径：吨转公斤必须为整数
    from sortyield.material_recovery.shortfall.engine import parse_receipt

    tonne = parse_receipt(receipt(input_kg="1.000", output_kg="0.760", unit="t"))
    kilo = parse_receipt(receipt(input_kg="1000", output_kg="760", unit="kg"))
    assert (tonne.input_kg, tonne.output_kg) == (kilo.input_kg, kilo.output_kg) == (
        1000,
        760,
    )
    with pytest.raises(ValueError, match="整数公斤"):
        parse_receipt(receipt(input_kg="1.1", unit="kg"))


def test_missing_stratum_batch_is_not_shortfall():
    row = current("P-6", DAY, 600, layers="上|中")
    settled = settle([row], CUT)
    assessments = assess(
        settled.lots,
        settle(history(), CUT).lots,
        workday_window(settled.lots),
        CUT,
    )
    result = assessments[0]
    assert result.eligible is False
    assert result.exclusion == ExclusionReason.MISSING_STRATUM.value


def test_out_of_support_batch_is_excluded():
    # 来料量远超历史工况，支撑距离超限，不算少产
    row = current("P-7", DAY, 3000, input_kg="5000")
    settled = settle([row], CUT)
    assessments = assess(
        settled.lots,
        settle(history(), CUT).lots,
        workday_window(settled.lots),
        CUT,
    )
    assert assessments[0].exclusion == ExclusionReason.OUT_OF_SUPPORT.value


def test_lower_bound_uses_only_samples_closed_before_lot_start():
    # 标签泄漏防护：开工当日或之后才关账的样本不得进入下界
    hist = history()
    leak_day = DAY
    hist.append(
        current(
            "LH-LEAK",
            leak_day,
            100,
            line="光选线",
            material="PET",
            receipt="H-LEAK",
            closed=leak_day.isoformat(),
            recorded=leak_day.isoformat() + "T01:00:00+00:00",
        )
    )
    settled = settle(hist, CUT)
    row = settle([current("P-1", DAY, 760)], CUT)
    assessments = assess(
        row.lots, settled.lots, workday_window(row.lots), CUT
    )
    # 下界仍为历史稳定的 0.80，未被 0.10 的泄漏样本拉低
    assert assessments[0].lower_rate == pytest.approx(0.80)
    assert assessments[0].floor_kg == 800


def test_insufficient_history_is_excluded():
    settled = settle([current("P-1", DAY, 760)], CUT)
    assessments = assess(
        settled.lots,
        settle(history(days=MIN_HISTORY - 1), CUT).lots,
        workday_window(settled.lots),
        CUT,
    )
    assert assessments[0].exclusion == ExclusionReason.INSUFFICIENT_HISTORY.value


def test_overproduction_never_offsets_shortfall():
    # 超产批 gap 恒为 0，且不抵消同组其他批的少产
    d1, d2 = DAY, DAY + timedelta(days=1)
    rows = [
        current("P-a", d1, 740),
        current("P-b", d2, 900),  # 超产
    ]
    settled = settle(rows, CUT)
    hist = settle(history(), CUT).lots
    assessments = assess(settled.lots, hist, workday_window(settled.lots), CUT)
    gaps = {row.lot: row.gap_kg for row in assessments}
    assert gaps == {"P-a": 60, "P-b": 0}
    candidates = select_candidates(assessments)
    # 只有一个作业日少产，不满足跨日条件
    assert candidates == ()


def test_cross_day_qualification_needs_two_distinct_workdays():
    d1, d2 = DAY, DAY + timedelta(days=1)
    rows = [
        current("P-a", d1, 740),
        current("P-b", d2, 750),
    ]
    settled = settle(rows, CUT)
    assessments = assess(
        settled.lots, settle(history(), CUT).lots, workday_window(settled.lots), CUT
    )
    candidates = select_candidates(assessments)
    assert len(candidates) == 1
    assert candidates[0].workdays == (d1, d2)
    assert candidates[0].cumulative_gap_kg == 60 + 50


def test_review_picks_largest_cumulative_gap_for_single_line():
    # 检修只够查一条线：选累计缺口最大的同线同材质项
    d1, d2 = DAY, DAY + timedelta(days=1)
    rows = [
        current("A1", d1, 740),
        current("A2", d2, 750),  # 光选线 PET 累计 110
        current("B1", d1, 660, line="涡电流线", material="PP", receipt="R-B1"),
        current("B2", d2, 650, line="涡电流线", material="PP", receipt="R-B2"),
    ]
    hist = history() + history(line="涡电流线", material="PP", rate=0.70)
    book = review(rows, hist, CUT)
    assert len(book.candidates) == 2
    order = book.order
    assert order.line == "光选线" and order.material == "PET"
    assert order.cumulative_gap_kg == 110
    assert {row.lot for row in order.lots} == {"A1", "A2"}
    # 候选按累计缺口降序
    assert book.candidates[0].cumulative_gap_kg >= book.candidates[1].cumulative_gap_kg


def test_window_keeps_only_recent_five_workdays():
    days = [DAY - timedelta(days=index) for index in range(7)][::-1]
    rows = [current(f"P-{index}", day, 760, receipt=f"R-W{index}")
            for index, day in enumerate(days)]
    settled = settle(rows, CUT)
    window = workday_window(settled.lots)
    assert len(window) == WINDOW_DAYS
    assert window == tuple(days[-WINDOW_DAYS:])


def test_no_candidate_means_no_review_order():
    book = review([current("P-1", DAY, 900)], history(), CUT)
    assert book.candidates == () and book.order is None


def test_deterministic_receipt_fingerprint():
    rows = [current("A1", DAY, 740),
            current("A2", DAY + timedelta(days=1), 750)]
    first = review(rows, history(), CUT)
    second = review(list(reversed(rows)), history(), CUT)
    assert first.order.receipt == second.order.receipt


def test_late_lot_excluded_but_queued_for_next_run():
    # 同料批一张已入账、一张晚到：晚到登记留痕，本次只用已入账版本
    rows = [
        current("P-1", DAY, 760),
        current("P-1", DAY, 760,
                recorded="2026-11-25T05:00:00+00:00", edition="2", receipt="R-LATE"),
    ]
    book = review(rows, history(), CUT)
    assert "P-1" in book.late_lots
    assessed = next(row for row in book.assessments if row.lot == "P-1")
    assert assessed.output_kg == 760
