from csv import DictReader

from . import diagnostics
from .engine import review
from .contracts import ExclusionReason


def read(path):
    with path.open(newline="", encoding="utf-8-sig") as source:
        return tuple(DictReader(source))


def build(raw, history_raw, cutoff):
    return review(raw, history_raw, cutoff)


def evidence(book):
    records = [
        {
            "料批": row.lot,
            "线别": row.line,
            "材质": row.material,
            "作业日": row.workday.isoformat(),
            "来料（kg）": row.input_kg,
            "实产（kg）": row.output_kg,
            "保守下界产率": row.lower_rate,
            "下界出料（kg）": row.floor_kg,
            "少产缺口（kg）": row.gap_kg,
            "判定": row.exclusion or ("少产" if row.eligible else "正常"),
        }
        for row in book.assessments
    ]
    candidates = [
        {
            "线别": item.line,
            "材质": item.material,
            "跨作业日": tuple(day.isoformat() for day in item.workdays),
            "累计少产缺口（kg）": item.cumulative_gap_kg,
            "涉及料批": tuple(row.lot for row in item.lots),
        }
        for item in book.candidates
    ]
    order = book.order
    return {
        "title": "少产复核单",
        "summary": (
            f"近 {len(book.window)} 个作业日，"
            f"复核线别 {order.line}（{order.material}），"
            f"累计缺口 {order.cumulative_gap_kg:,} 公斤，凭证 {order.receipt}"
            if order
            else "近五个作业日没有满足跨日少产条件的复核项"
        ),
        "作业窗口": tuple(day.isoformat() for day in book.window),
        "records": records,
        "候选缺口": candidates,
        "晚到料批": book.late_lots,
        "磅单结果": book.decisions,
        "复核单": None
        if order is None
        else {
            "线别": order.line,
            "材质": order.material,
            "累计少产缺口（kg）": order.cumulative_gap_kg,
            "跨作业日": tuple(day.isoformat() for day in order.workdays),
            "复核料批": [
                {
                    "料批": row.lot,
                    "作业日": row.workday.isoformat(),
                    "少产缺口（kg）": row.gap_kg,
                    "下界出料（kg）": row.floor_kg,
                    "实产（kg）": row.output_kg,
                }
                for row in order.lots
            ],
            "凭证": order.receipt,
        },
        "排除口径": tuple(reason.value for reason in ExclusionReason),
        "诊断": {**diagnostics.report({"records": records}), "标题": "线别少产缺口"},
    }
