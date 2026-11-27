from datetime import datetime, timezone
from pathlib import Path

from sortyield.material_recovery.shortfall import service
from sortyield.pipeline import DATA, run

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"
CUT = datetime(2026, 11, 25, 3, tzinfo=timezone.utc)


def book():
    return service.build(
        service.read(DATA_DIR / "actual_yield_receipts.csv"),
        service.read(DATA_DIR / "actual_yield_history.csv"),
        CUT,
    )


def test_sample_data_drives_a_single_line_review_order():
    evidence = service.evidence(book())
    order = evidence["复核单"]
    assert order["线别"] == "涡电流线" and order["材质"] == "PP"
    assert order["累计少产缺口（kg）"] == 110
    # 凭证为 14 位哈希，可复核
    assert len(order["凭证"]) == 14


def test_exclusion_reasons_are_visible_in_records():
    evidence = service.evidence(book())
    rulings = {row["料批"]: row["判定"] for row in evidence["records"]}
    assert rulings["P-306"] == "抽检缺层"
    assert rulings["P-307"] == "超出历史工况"
    assert rulings["P-308"] == "磅单冲突"


def test_late_receipt_is_listed_but_not_assessed():
    evidence = service.evidence(book())
    assert evidence["晚到料批"] == ("P-309",)
    assert "P-309" not in {row["料批"] for row in evidence["records"]}


def test_overproduction_does_not_offset_group_gap():
    evidence = service.evidence(book())
    pet = next(item for item in evidence["候选缺口"] if item["线别"] == "光选线")
    # P-303 超产不参与，PET 组只累计 P-301/P-302 的 60+40
    assert pet["累计少产缺口（kg）"] == 100


def test_pipeline_attaches_shortfall_under_material_recovery_stage():
    result = run()
    stage = result["stages"][5]
    assert stage["title"] == "磅单结转"
    evidence = stage["少产复核"]
    assert evidence["复核单"]["线别"] == "涡电流线"
    assert len(evidence["作业窗口"]) == 5


def test_shortfall_review_is_independent_of_bunker_capacity():
    # 复核依据实产回单，不应随仓位额度变化
    narrow = run(1)["stages"][5]["少产复核"]
    wide = run(100)["stages"][5]["少产复核"]
    assert narrow == wide


def test_service_reads_csv_from_pipeline_data_dir():
    assert (DATA / "actual_yield_receipts.csv").exists()
    assert (DATA / "actual_yield_history.csv").exists()
    rows = service.read(DATA / "actual_yield_receipts.csv")
    assert rows and "layers" in rows[0]


def test_no_review_summary_when_no_candidate():
    # 全部超产时不出复核单，但证据结构完整
    evidence = service.evidence(
        service.build(
            service.read(DATA_DIR / "actual_yield_history.csv"),
            service.read(DATA_DIR / "actual_yield_history.csv"),
            CUT,
        )
    )
    assert evidence["复核单"] is None
    assert "没有满足跨日少产条件" in evidence["summary"]
