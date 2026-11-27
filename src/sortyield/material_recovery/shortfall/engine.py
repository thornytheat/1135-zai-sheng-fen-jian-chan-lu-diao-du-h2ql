from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from math import ceil, fsum

from .contracts import (
    ExclusionReason,
    LotAssessment,
    ProductionLot,
    Receipt,
    ReceiptState,
    ReviewBook,
    ReviewOrder,
    SettleResult,
    ShortfallCandidate,
)

WINDOW_DAYS = 5
REQUIRED_LAYERS = ("上", "中", "下")
# 保守下界分位：只取下侧尾部分位，宁可多报复核也不掩盖少产
LOWER_QUANTILE = 0.10
# 与产率拟合 TRAP-44 同一支撑距离口径
SUPPORT_DISTANCE_LIMIT = 2.5
MIN_HISTORY = 5


def parse_receipt(record):
    unit = record["unit"]
    if unit not in ("kg", "t"):
        raise ValueError("计量单位不支持")
    scale = 1000 if unit == "t" else 1
    input_kg = _integer_kg(record["input_kg"], scale)
    output_kg = _integer_kg(record["output_kg"], scale)
    layers = tuple(
        layer.strip()
        for layer in str(record["layers"]).split("|")
        if layer.strip()
    )
    recorded = datetime.fromisoformat(record["recorded"])
    if recorded.utcoffset() is None:
        raise ValueError("回单登记时间须附时区")
    return Receipt(
        record["receipt"].strip(),
        record["lot"].strip(),
        record["line"].strip(),
        record["material"].strip(),
        date.fromisoformat(record["workday"]),
        input_kg,
        output_kg,
        date.fromisoformat(record["closed"]),
        recorded.astimezone(timezone.utc),
        int(record["edition"]),
        layers,
    )


def _integer_kg(raw, scale):
    try:
        quantity = Decimal(str(raw)) * scale
    except InvalidOperation as error:
        raise ValueError("读数无法解析") from error
    if not quantity.is_finite() or quantity != quantity.to_integral_value():
        raise ValueError("读数不是整数公斤")
    return int(quantity)


def settle(raw, cutoff):
    """解析实产回单：坏行、晚到、重复各自归因，同版异值整张隔离。

    晚到回单对应料批只进下一次复核；同版冲突的料批在本次评估中排除。
    """
    editions = defaultdict(set)
    decisions = []
    late_lots = set()
    for entry in raw:
        token = entry.get("receipt", "")
        try:
            receipt = parse_receipt(entry)
        except (ValueError, AttributeError, TypeError, KeyError):
            decisions.append((token, ReceiptState.CORRUPT))
            continue
        if receipt.recorded > cutoff:
            # 晚到的实产记录只进下一次复核
            decisions.append((token, ReceiptState.LATE))
            late_lots.add(receipt.lot)
            continue
        if receipt in editions[token]:
            decisions.append((token, ReceiptState.DUPLICATE))
            continue
        editions[token].add(receipt)
    allocations = defaultdict(list)
    conflict_tokens = set()
    for token, group in sorted(editions.items()):
        highest = max(row.edition for row in group)
        latest = {row for row in group if row.edition == highest}
        if len(latest) > 1:
            decisions.append((token, ReceiptState.AMBIGUOUS))
            conflict_tokens.add(token)
            continue
        allocations[next(iter(latest)).lot].append(next(iter(latest)))
    conflict_lots = {
        receipt.lot
        for token in conflict_tokens
        for receipt in editions[token]
    }
    lots = []
    for lot, items in sorted(allocations.items()):
        if len({(row.line, row.material, row.workday) for row in items}) != 1:
            decisions.extend((row.receipt, ReceiptState.AMBIGUOUS) for row in items)
            conflict_lots.add(lot)
            continue
        if lot in conflict_lots:
            # 同料批存在同版冲突回单：正常回单仍归因，但整批标记冲突、
            # 不把任何冲突回单重量并入，评估阶段统一以「磅单冲突」排除。
            decisions.extend((row.receipt, ReceiptState.ACCEPTED) for row in items)
            continue
        decisions.extend((row.receipt, ReceiptState.ACCEPTED) for row in items)
        first = items[0]
        layers = tuple(sorted({layer for row in items for layer in row.layers}))
        lots.append(
            ProductionLot(
                lot,
                first.line,
                first.material,
                first.workday,
                max(row.closed for row in items),
                max(row.recorded for row in items),
                sum(row.input_kg for row in items),
                sum(row.output_kg for row in items),
                layers,
                len(items),
            )
        )
    # 冲突料批不参与重量归并，但保留占位料批，
    # 让该批在评估明细中以「磅单冲突」显式排除而不是静默消失。
    conflict_representative = {}
    for token in sorted(conflict_tokens):
        for row in sorted(editions[token], key=lambda item: item.receipt):
            conflict_representative.setdefault(row.lot, row)
    for lot in sorted(conflict_lots):
        source = conflict_representative.get(lot)
        if source is None:
            # 异线/异材质归并冲突：从该料批已归并回单取代表
            source = allocations[lot][0]
        lots.append(
            ProductionLot(
                lot,
                source.line,
                source.material,
                source.workday,
                source.closed,
                source.recorded,
                source.input_kg,
                source.output_kg,
                source.layers,
                0,
            )
        )
    lots.sort(key=lambda row: (row.workday, row.lot))
    return SettleResult(
        tuple(lots),
        tuple(sorted(decisions)),
        tuple(sorted(late_lots)),
        tuple(sorted(conflict_lots)),
    )


def workday_window(lots, size=WINDOW_DAYS):
    """近 size 个作业日：按实际出现过的作业日去重取末尾窗口。"""
    days = sorted({lot.workday for lot in lots})
    return tuple(days[-size:])


def _eligible_history(history, line, material, workday, cutoff):
    """每批只用开工前已关账、且截点前已登记的样本，防止标签泄漏。"""
    return [
        row
        for row in history
        if row.line == line
        and row.material == material
        and row.workday < workday
        and row.closed < workday
        and row.recorded <= cutoff
    ]


def _support_distance(input_kg, samples):
    values = [row.input_kg for row in samples]
    center = fsum(values) / len(values)
    spread = max(
        1e-6,
        (fsum((value - center) ** 2 for value in values) / len(values)) ** 0.5,
    )
    low, high = min(values), max(values)
    return max(low - input_kg, input_kg - high, 0) / spread


def _conservative_lower_rate(samples):
    rates = sorted(row.output_kg / row.input_kg for row in samples)
    index = min(len(rates), ceil(LOWER_QUANTILE * (len(rates) + 1))) - 1
    return rates[index]


def _excluded(lot, reason):
    return LotAssessment(
        lot.lot,
        lot.line,
        lot.material,
        lot.workday,
        lot.input_kg,
        lot.output_kg,
        None,
        0,
        0,
        False,
        reason.value,
    )


def assess(lots, history, window, cutoff, conflict_lots=()):
    conflicts = set(conflict_lots)
    results = []
    for lot in sorted(lots, key=lambda row: (row.workday, row.lot)):
        if lot.workday not in window:
            continue
        if lot.lot in conflicts:
            results.append(_excluded(lot, ExclusionReason.CONFLICT))
            continue
        if not all(layer in lot.layers for layer in REQUIRED_LAYERS):
            results.append(_excluded(lot, ExclusionReason.MISSING_STRATUM))
            continue
        samples = _eligible_history(
            history, lot.line, lot.material, lot.workday, cutoff
        )
        if len(samples) < MIN_HISTORY:
            results.append(_excluded(lot, ExclusionReason.INSUFFICIENT_HISTORY))
            continue
        if _support_distance(lot.input_kg, samples) > SUPPORT_DISTANCE_LIMIT:
            results.append(_excluded(lot, ExclusionReason.OUT_OF_SUPPORT))
            continue
        lower_rate = _conservative_lower_rate(samples)
        floor_kg = int(lot.input_kg * lower_rate)
        gap_kg = max(0, floor_kg - lot.output_kg)
        results.append(
            LotAssessment(
                lot.lot,
                lot.line,
                lot.material,
                lot.workday,
                lot.input_kg,
                lot.output_kg,
                round(lower_rate, 6),
                floor_kg,
                gap_kg,
                gap_kg > 0,
                None,
            )
        )
    return tuple(results)


def select_candidates(assessments):
    """同线同材质在不同作业日都低于下界才有资格，超产不抵少产。"""
    grouped = defaultdict(list)
    for row in assessments:
        if row.exclusion is None:
            grouped[(row.line, row.material)].append(row)
    candidates = []
    for (line, material), rows in sorted(grouped.items()):
        short_rows = tuple(
            sorted(
                (row for row in rows if row.eligible),
                key=lambda row: (row.workday, row.lot),
            )
        )
        short_days = tuple(sorted({row.workday for row in short_rows}))
        if len(short_days) < 2:
            continue
        candidates.append(
            ShortfallCandidate(
                line,
                material,
                short_days,
                short_rows,
                sum(row.gap_kg for row in short_rows),
            )
        )
    return tuple(
        sorted(
            candidates,
            key=lambda item: (-item.cumulative_gap_kg, item.line, item.material),
        )
    )


def open_review(candidates):
    """检修只够查一条线：取累计缺口最大的项开少产复核单。"""
    if not candidates:
        return None
    winner = candidates[0]
    signature = repr(
        (
            winner.line,
            winner.material,
            winner.workdays,
            tuple((row.lot, row.gap_kg) for row in winner.lots),
        )
    )
    receipt = sha256(signature.encode()).hexdigest()[:14]
    return ReviewOrder(
        winner.line,
        winner.material,
        winner.cumulative_gap_kg,
        winner.workdays,
        winner.lots,
        receipt,
    )


def review(raw, history_raw, cutoff):
    settled = settle(raw, cutoff)
    history_settled = settle(history_raw, cutoff)
    window = workday_window(settled.lots)
    assessments = assess(
        settled.lots,
        history_settled.lots,
        window,
        cutoff,
        settled.conflict_lots,
    )
    candidates = select_candidates(assessments)
    return ReviewBook(
        cutoff,
        window,
        settled.decisions,
        assessments,
        candidates,
        open_review(candidates),
        settled.late_lots,
    )
