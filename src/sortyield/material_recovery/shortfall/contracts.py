from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum


class ReceiptState(StrEnum):
    ACCEPTED = "已归批"
    CORRUPT = "回单无效"
    AMBIGUOUS = "磅单冲突"
    LATE = "晚到待下次复核"
    DUPLICATE = "重复回单"


class ExclusionReason(StrEnum):
    CONFLICT = "磅单冲突"
    MISSING_STRATUM = "抽检缺层"
    OUT_OF_SUPPORT = "超出历史工况"
    INSUFFICIENT_HISTORY = "开工前样本不足"


@dataclass(frozen=True, order=True)
class Receipt:
    receipt: str
    lot: str
    line: str
    material: str
    workday: date
    input_kg: int
    output_kg: int
    closed: date
    recorded: datetime
    edition: int
    layers: tuple[str, ...]

    def __post_init__(self):
        if not all((self.receipt, self.lot, self.line, self.material)):
            raise ValueError("回单编号、料批、线别或材质缺失")
        if self.input_kg <= 0 or not 0 <= self.output_kg <= self.input_kg:
            raise ValueError("实产回单重量越界")
        if self.closed < self.workday:
            raise ValueError("关账日早于作业日")
        if self.recorded.utcoffset() is None:
            raise ValueError("回单登记时间须附时区")
        if self.edition < 1 or not self.layers:
            raise ValueError("更正版本或抽检层位无效")


@dataclass(frozen=True)
class ProductionLot:
    lot: str
    line: str
    material: str
    workday: date
    closed: date
    recorded: datetime
    input_kg: int
    output_kg: int
    layers: tuple[str, ...]
    receipts: int


@dataclass(frozen=True)
class SettleResult:
    lots: tuple[ProductionLot, ...]
    decisions: tuple[tuple[str, ReceiptState], ...]
    late_lots: tuple[str, ...]
    conflict_lots: tuple[str, ...]


@dataclass(frozen=True)
class LotAssessment:
    lot: str
    line: str
    material: str
    workday: date
    input_kg: int
    output_kg: int
    lower_rate: float | None
    floor_kg: int
    gap_kg: int
    eligible: bool
    exclusion: str | None


@dataclass(frozen=True)
class ShortfallCandidate:
    line: str
    material: str
    workdays: tuple[date, ...]
    lots: tuple[LotAssessment, ...]
    cumulative_gap_kg: int

    def __post_init__(self):
        if self.cumulative_gap_kg < 0:
            raise ValueError("累计少产缺口不能为负")
        if any(row.gap_kg < 0 for row in self.lots):
            raise ValueError("超产不得抵减少产缺口")


@dataclass(frozen=True)
class ReviewOrder:
    line: str
    material: str
    cumulative_gap_kg: int
    workdays: tuple[date, ...]
    lots: tuple[LotAssessment, ...]
    receipt: str


@dataclass(frozen=True)
class ReviewBook:
    cutoff: datetime
    window: tuple[date, ...]
    decisions: tuple[tuple[str, ReceiptState], ...]
    assessments: tuple[LotAssessment, ...]
    candidates: tuple[ShortfallCandidate, ...]
    order: ReviewOrder | None
    late_lots: tuple[str, ...]
