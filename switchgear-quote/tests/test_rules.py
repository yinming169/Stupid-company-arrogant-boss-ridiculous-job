"""switchgear-quote 回归测试套件：覆盖全格式识图修复、分类器修复与单位标准格式硬门禁。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from openpyxl import Workbook, load_workbook

from build_quote import build_standard
from classify import (
    _power_prefix,
    derive_copper,
    extract_by_blocks,
    extract_from_tables,
    extract_items,
    find_models,
)
from common import COPPER_DENSITY, copper_weight_kg, group_text_rows
from copper_segments import build_from_preset
from dispatch import classify_file
from extract_ocr import _dedup_boxes, _tile_coords
from validate_quote_format import validate_quote_xlsx


class RecognitionAndFormatRegressionTest(unittest.TestCase):
    def test_dispatch_dwg_automated(self):
        kind, _ = classify_file("test.dwg")
        self.assertEqual(kind, "dwg")

    def test_copper_density_unified_8_96(self):
        self.assertAlmostEqual(COPPER_DENSITY, 8.96)
        # 40x5 = 200 mm2, L=1m => 8.96 * 1 * 200 / 1000 = 1.792 -> 1.79
        self.assertAlmostEqual(copper_weight_kg(1.0, 200, 1), 1.79)

    def test_group_text_rows_pdf_and_dxf(self):
        spans = [
            {"text": "GSB2-63/3P", "x": 10, "y": 100.0, "size": 10, "page": 1},
            {"text": "3只", "x": 180, "y": 102.5, "size": 10, "page": 1},
            {"text": "GSM2-125M/3300", "x": 10, "y": 130.0, "size": 10, "page": 1},
        ]
        rows = group_text_rows(spans, y_desc=False)
        self.assertEqual(len(rows), 2)
        self.assertIn("GSB2-63/3P 3只", rows[0]["text"])

    def test_reference_sheet_models_and_nh40_fix(self):
        # 贵单位参考表高频型号必须全部命中
        for sample, expected_name in [
            ("GSB2-63/3P D63", "微型断路器"),
            ("GSM2-125M/3300 80A", "塑壳断路器"),
            ("GSC1-4010 M7", "交流接触器"),
            ("JRS4 30-40A", "热过载继电器"),
            ("IPE300-0011-4", "变频器"),
            ("MD580-4T176B", "变频器"),
            ("XJ9100A", "多功能电力仪表"),
            ("CL2-523R", "指示灯"),
            ("CR-MX230AC4L", "中间继电器"),
            ("NH40-250/3P", "隔离开关"),  # 修复前会误判为双电源
        ]:
            hits = find_models(sample)
            self.assertTrue(hits, f"未识别型号: {sample}")
            self.assertEqual(hits[0][1], expected_name, f"{sample} 识别成了 {hits[0][1]}")

    def test_dxf_english_layer_attribs_layout_isolation_and_raw_text(self):
        # 英文图层 + ATTRIB 属性 + 跨 Layout 隔离 + 塑壳 In= 与软启 kW 保留
        ext = {
            "inserts": [
                {
                    "layout": "Model", "block": "BLK_MCCB", "layer": "0",
                    "attribs": {"MODEL": "GSM2-250/3P In=180A 电动机保护"},
                    "x": 100.0, "y": 100.0,
                },
                {
                    "layout": "Model", "block": "BLK_SS", "layer": "E-SYM",
                    "attribs": {},
                    "x": 200.0, "y": 100.0,
                },
            ],
            "texts": [
                {"layout": "Model", "text": "RQ1", "layer": "0", "x": 120.0, "y": 180.0, "h": 10.0},
                {"layout": "Model", "text": "JJR2000 适配电机功率75kW", "layer": "0", "x": 210.0, "y": 105.0, "h": 10.0},
                # PaperSpace 的同名坐标柜号不应干扰 Model
                {"layout": "Layout1", "text": "WRONG99", "layer": "0", "x": 100.0, "y": 100.0, "h": 10.0},
            ],
            "rows": [],
        }
        items, stats = extract_by_blocks(ext)
        self.assertEqual(stats["matched"], 2)
        res = extract_items(ext)
        by_name = {i["name"]: i for i in res["items"]}
        self.assertEqual(by_name["塑壳断路器"]["cabinet"], "RQ1")
        self.assertIn("In=180A", by_name["塑壳断路器"]["model"])
        self.assertIn("电动机保护", by_name["塑壳断路器"]["model"])
        self.assertIn("适配电机功率 75kW。", by_name["软启动器"]["model"])

    def test_pdf_structured_table_extraction(self):
        ext = {
            "tables": [
                {
                    "page": 1,
                    "rows": [
                        ["序号", "柜号", "名称", "型号规格", "单位", "数量"],
                        ["1", "AP1", "微型断路器", "GSB2-63/3P D63", "只", "4"],
                        ["2", "AP1", "塑壳断路器", "MCCB/3P In=100A", "只", "2"],
                    ],
                }
            ],
            "rows": [],
            "inserts": [],
            "texts": [],
        }
        items = extract_from_tables(ext)
        self.assertEqual(len(items), 2)
        qmap = {i["name"]: (i["cabinet"], i["qty"], i["qty_conf"]) for i in items}
        self.assertEqual(qmap["微型断路器"], ("AP1", 4, "high"))
        self.assertEqual(qmap["塑壳断路器"], ("AP1", 2, "high"))

    def test_ocr_tiling_and_dedup(self):
        coords = _tile_coords(4000, tile_size=1800, overlap=200)
        self.assertGreaterEqual(len(coords), 3)
        self.assertEqual(coords[-1][1], 4000)
        deduped = _dedup_boxes([
            {"text": "MCB-63A/3P", "x": 100, "y": 200, "conf": 0.95},
            {"text": "MCB-63A/3P", "x": 105, "y": 204, "conf": 0.80},
        ])
        self.assertEqual(len(deduped), 1)
        self.assertAlmostEqual(deduped[0]["conf"], 0.95)

    def test_power_not_confused(self):
        self.assertEqual(_power_prefix("软启动器90kW"), "")
        self.assertIn("75", _power_prefix("电机功率75kW"))
        self.assertEqual(derive_copper([], None, 2, [])[0], [])

    def test_standard_format_icu_and_validator_gate(self):
        data = {
            "cabinets": [{"id": "RQ1", "count": 1}, {"id": "RQ2", "count": 2}],
            "items": [
                {
                    "cabinet": "RQ1", "name": "微型断路器", "model": "MCB-63A/3P",
                    "breaking_capacity": "Icu≧10kA", "qty": 2, "unit": "只",
                    "amount": None, "cost_amount": None,
                },
                {
                    "cabinet": "RQ2", "name": "框架断路器", "model": "ACB-1600/3",
                    "breaking_capacity": "Icu≧65kA", "qty": 1, "unit": "台",
                    "amount": None, "cost_amount": None,
                },
            ],
        }
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "quote.xlsx")
            build_standard(data, f, validate=True)
            self.assertEqual(validate_quote_xlsx(f), [])
            wb = load_workbook(f)
            ws = wb.active
            self.assertEqual(wb.sheetnames, ["分项报价表"])
            self.assertIn("Icu≧10kA", ws["C2"].value)
            self.assertIn("Icu≧65kA", ws["C10"].value)

            # 篡改测试：私自增加第 7 列必须被格式门禁拦截
            ws["G1"] = "非法第7列"
            bad = os.path.join(d, "bad.xlsx")
            wb.save(bad)
            errs = validate_quote_xlsx(bad)
            self.assertTrue(any("禁止超过 6 列" in e for e in errs))


    def test_acb_incoming_copper_preset_single_and_double(self):
        # 单拼 TMY-100x10 (1000mm2): ABC=4.5m*3*1=13.5m; N/PE各1m自动取半=500mm2 (TMY-50x10)
        res1 = build_from_preset("acb_incoming_1000x1000x2200", "AA1", 100, 10, phase_parallel=1)
        segs1 = {s["phase"]: s for s in res1["segments"]}
        self.assertAlmostEqual(segs1["ABC"]["net_length_m"], 13.5)
        self.assertAlmostEqual(segs1["N"]["net_length_m"], 1.0)
        self.assertAlmostEqual(segs1["PE"]["net_length_m"], 1.0)
        self.assertAlmostEqual(segs1["N"]["width_mm"] * segs1["N"]["thickness_mm"], 500.0)
        self.assertAlmostEqual(segs1["PE"]["width_mm"] * segs1["PE"]["thickness_mm"], 500.0)
        # 理论净重: 100*10*13.5*0.00896 + 500*1*0.00896*2 = 120.96 + 8.96 = 129.92 kg
        self.assertAlmostEqual(res1["total_weight_kg"], 129.92, places=4)

        # 双拼 2*(100x10) (2000mm2): ABC=4.5m*3*2=27.0m; N/PE各1m自动取半=1000mm2 (TMY-100x10)
        res2 = build_from_preset("acb_incoming_1000x1000x2200", "AA1", 100, 10, phase_parallel=2)
        segs2 = {s["phase"]: s for s in res2["segments"]}
        self.assertAlmostEqual(segs2["ABC"]["net_length_m"], 27.0)
        self.assertAlmostEqual(segs2["N"]["width_mm"] * segs2["N"]["thickness_mm"], 1000.0)
        # 图纸明确给出 N/PE 规格时优先按图纸
        res3 = build_from_preset("acb_incoming_1000x1000x2200", "AA1", 100, 10, phase_parallel=1, n_spec=(60, 6), pe_spec=(40, 5))
        segs3 = {s["phase"]: s for s in res3["segments"]}
        self.assertAlmostEqual(segs3["N"]["width_mm"], 60.0)
        self.assertAlmostEqual(segs3["PE"]["width_mm"], 40.0)

if __name__ == "__main__":
    unittest.main()
