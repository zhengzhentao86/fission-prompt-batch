#!/usr/bin/env python3
import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fission.py"
spec = importlib.util.spec_from_file_location("fission", SCRIPT)
fission = importlib.util.module_from_spec(spec)
sys.modules["fission"] = fission
spec.loader.exec_module(fission)

MASTER = """标题
基础属性：竖屏9:16。
人物：25岁女生，短发。
场景：车内主驾，白天。
台词严格对应画面：
0-3秒：你好。
3-8秒：真好用。
负面约束：不要字幕。"""


def make_payload(orig, new_prefix="新人物", versions=10):
    items = []
    for i in range(1, versions + 1):
        items.append({
            "version": f"V{i}",
            "label": f"V{i}｜标签{i}",
            "change_note": f"第{i}版改动",
            "new_1": f"人物：{new_prefix}{i}。",
            "new_2": "",
            "new_3": "",
            "new_4": "",
        })
    return {
        "target_modules": "人物",
        "orig_1": orig,
        "orig_2": "",
        "orig_3": "",
        "orig_4": "",
        "items": items,
    }


class ValidationTest(unittest.TestCase):
    def test_valid_single_slot(self):
        orig = "人物：25岁女生，短发。"
        data = make_payload(orig)
        normalized, errors, warnings, modules, origs = fission.validate_variants(MASTER, data)
        self.assertEqual(errors, [])
        self.assertEqual(modules, "人物")
        self.assertEqual(len(normalized), 10)
        records = fission.build_records(
            {"master": {"name": "测试", "record_id": "rec1", "prompt": MASTER}},
            normalized, modules, origs
        )
        self.assertEqual(len(records), 10)
        self.assertEqual(records[0]["版本号"], "V1")
        self.assertEqual(records[0]["对应母版"], [{"id": "rec1"}])
        self.assertEqual(records[0]["生成状态"], ["待生成"])

    def test_non_contiguous_orig_rejected(self):
        bad_orig = "人物：25岁女生，短发。\n台词严格对应画面："
        data = make_payload(bad_orig)
        _normalized, errors, _warnings, _m, _o = fission.validate_variants(MASTER, data)
        self.assertTrue(any("未在母版中逐字命中" in e for e in errors))

    def test_overlapping_slots_rejected(self):
        data = make_payload("人物：25岁女生，短发。")
        data["orig_2"] = "25岁女生"
        for item in data["items"]:
            item["new_2"] = "28岁男生"
        _n, errors, _w, _m, _o = fission.validate_variants(MASTER, data)
        self.assertTrue(any("区间重叠" in e for e in errors))

    def test_wrong_version_count(self):
        data = make_payload("人物：25岁女生，短发。", versions=9)
        _n, errors, _w, _m, _o = fission.validate_variants(MASTER, data)
        self.assertTrue(any("恰好 10 条" in e for e in errors))

    def test_empty_unused_slot_with_new_value_rejected(self):
        data = make_payload("人物：25岁女生，短发。")
        data["items"][0]["new_2"] = "不该有内容"
        _n, errors, _w, _m, _o = fission.validate_variants(MASTER, data)
        self.assertTrue(any("orig_2 为空" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
