"""04-wf-simulation-hardening P1 特性回归测试（P1.2 Diff 图 / P1.3 OCR 缓存 / P1.4 宽容匹配档）。"""

from __future__ import annotations

import json
from pathlib import Path

from tests.core.simulation.test_runner import change_workflow

from lvjiang.runtime.simulation.demo import make_demo
from lvjiang.runtime.simulation.runner import run_cases


def _load_spec(root: Path) -> dict:
    return json.loads((root / "scenario.json").read_text(encoding="utf-8"))


def _save_spec(root: Path, spec: dict) -> None:
    (root / "scenario.json").write_text(
        json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def test_action_mismatch_generates_diff_overlay(tmp_path):
    case = tmp_path / "mismatch_case"
    make_demo(case)
    # 故意点在完全偏离预期按钮的右下角
    change_workflow(case, "click (0.8, 0.8)\nreturn 0\n")

    result = run_cases([case], tmp_path / "out", jobs=1)[0]
    assert result["status"] == "unsupported"
    assert result["code"] == "unsupported_transition"
    assert result["mismatch_diff"] == "mismatch_diff.png"
    diff_file = Path(result["case_directory"]) / "mismatch_diff.png"
    assert diff_file.is_file()
    assert diff_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_ocr_cache_hits_on_second_run_and_disabled_by_default(tmp_path):
    case = tmp_path / "demo_cache"
    make_demo(case)
    cache_dir = tmp_path / "ocr_cache"

    # demo 脚本对同一张 "12345" 帧做 2 次 OCR、对 "67890" 做 1 次 OCR：
    # 首次冷启动第 2 次查 "12345" 即命中 1 次；二次运行全部 3 次均命中
    first = run_cases([case], tmp_path / "out1", jobs=1, ocr_cache=cache_dir)[0]
    assert first["status"] == "passed"
    assert first["cached"] == 1
    assert list(cache_dir.rglob("*.json"))

    second = run_cases([case], tmp_path / "out2", jobs=1, ocr_cache=cache_dir)[0]
    assert second["status"] == "passed"
    assert second["cached"] == 3

    no_cache = run_cases([case], tmp_path / "out3", jobs=1, ocr_cache=None)[0]
    assert no_cache["status"] == "passed"
    assert no_cache["cached"] == 0


def test_tolerant_box_and_stay_mismatch_policy(tmp_path):
    # demo 帧尺寸为 640x160，click 边严格框为 [70, 60, 200, 130]
    # 1) tolerance=0.05 宽容命中（x 容差 +32px 到 232px）：点击 (216, 95) -> passed 且 tolerated_mismatch == 1
    tol_case = tmp_path / "tol_case"
    make_demo(tol_case)
    spec = _load_spec(tol_case)
    click_edge = next(e for e in spec["edges"] if e["action"] == "click")
    click_edge["match"]["tolerance"] = 0.05
    spec["terminal"] = ["loading"]
    _save_spec(tol_case, spec)
    change_workflow(tol_case, "click (0.3375, 0.59375)\nreturn 0\n")

    # 2) mismatch_policy="stay"：一次失配原地停留，二次点中框中心 (135, 95) 恢复通过
    stay_ok = tmp_path / "stay_ok"
    make_demo(stay_ok)
    spec_ok = _load_spec(stay_ok)
    spec_ok["mismatch_policy"] = "stay"
    spec_ok["terminal"] = ["loading"]
    spec_ok.setdefault("limits", {})["max_tolerated_mismatches"] = 2
    _save_spec(stay_ok, spec_ok)
    change_workflow(stay_ok, "click (0.8, 0.8)\nclick (0.2109, 0.59375)\nreturn 0\n")

    # 3) mismatch_policy="stay" 超出预算 -> 立即失败并生成 mismatch_diff.png
    stay_fail = tmp_path / "stay_fail"
    make_demo(stay_fail)
    spec_fail = _load_spec(stay_fail)
    spec_fail["mismatch_policy"] = "stay"
    spec_fail["terminal"] = ["loading"]
    spec_fail.setdefault("limits", {})["max_tolerated_mismatches"] = 1
    _save_spec(stay_fail, spec_fail)
    change_workflow(stay_fail, "click (0.8, 0.8)\nclick (0.8, 0.8)\nreturn 0\n")

    r_tol, r_stay_ok, r_stay_fail = run_cases(
        [tol_case, stay_ok, stay_fail], tmp_path / "out", jobs=3
    )

    assert r_tol["status"] == "passed"
    assert r_tol["tolerated_mismatch"] == 1

    assert r_stay_ok["status"] == "passed"
    assert r_stay_ok["tolerated_mismatch"] == 1

    assert r_stay_fail["status"] == "unsupported"
    assert r_stay_fail["code"] == "unsupported_transition"
    assert r_stay_fail["tolerated_mismatch"] == 1
    assert r_stay_fail["mismatch_diff"] == "mismatch_diff.png"
    assert (Path(r_stay_fail["case_directory"]) / "mismatch_diff.png").is_file()
