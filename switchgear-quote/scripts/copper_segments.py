"""铜排分段计算：输入各真实或明确假设的下料段，或按企业典型柜型预设规则生成分段，输出可追溯净长和净重。

口径与 references/铜排计算规则_统一口径.md 保持一致：
- 密度系数 0.00896 对应 ρ=8.96 g/cm³，本技能统一采用此值。
- 支持从 references/copper_preset_rules.json 读取典型柜型预设（如框架断路器进线柜 1000×1000×2200：
  ABC 平均每相 4.5m、双拼×2；N 排与 PE 排各 1.0m，图纸有规格按图纸，无规格自动取相排总截面积的 1/2）。
- 净重不含镀层、损耗、排样余料与辅件；损耗率未知时留空，不默认固定百分比。
"""
import argparse
import os
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from common import read_json, setup_stdout, write_json

DEFAULT_PRESET_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "references",
    "copper_preset_rules.json",
)

# 常用低压矩形铜排标准规格表（用于按目标截面积反查最近不小于目标值的标准排规格）
STANDARD_BUSBAR_SPECS = [
    (20, 3), (25, 3), (30, 4), (40, 4), (40, 5), (50, 5), (50, 6),
    (50, 8), (50, 10), (60, 6), (60, 8), (60, 10), (80, 6), (80, 8),
    (80, 10), (100, 8), (100, 10), (120, 10), (125, 8), (125, 10),
]


def _pick_half_spec(phase_w, phase_t, phase_parallel):
    """按相排总截面积（宽×厚×并联片数）的 1/2 计算目标截面积，并给出匹配的标称宽厚（优先精确相等）。"""
    target_area = Decimal(str(phase_w)) * Decimal(str(phase_t)) * Decimal(str(phase_parallel)) / Decimal("2")
    # 1. 若有标准规格截面积精确等于 target_area，优先选用
    for w, t in STANDARD_BUSBAR_SPECS:
        if Decimal(w) * Decimal(t) == target_area:
            return Decimal(w), Decimal(t), f"TMY-{w}×{t}（按相排总截面积1/2={target_area}mm²推算）"
    # 2. 否则按厚度不变、宽度取半（保证截面积严格等于 1/2）
    half_w = (Decimal(str(phase_w)) * Decimal(str(phase_parallel))) / Decimal("2")
    return half_w, Decimal(str(phase_t)), f"按相排总截面积1/2（{target_area}mm²，等效{half_w}×{phase_t}，待按标准排归档）"


def load_preset(preset_id, preset_file=DEFAULT_PRESET_FILE):
    cfg = read_json(preset_file)
    for item in cfg.get("presets", []):
        if item.get("id") == preset_id:
            return item
    raise ValueError(f"未找到预设规则: {preset_id}")


def build_from_preset(
    preset_id,
    cabinet,
    phase_width_mm,
    phase_thickness_mm,
    phase_parallel=1,
    n_spec=None,
    pe_spec=None,
    preset_file=DEFAULT_PRESET_FILE,
):
    """按企业典型柜型预设生成标准分段文档并完成净长/净重核算。

    n_spec / pe_spec 为 None 时自动取相排总截面积（宽×厚×并联片数）的 1/2；
    若图纸有明确规格，传入 (width_mm, thickness_mm) 元组则严格按图纸执行。
    """
    rule = load_preset(preset_id, preset_file=preset_file)
    p_cfg = rule["phase_abc"]
    n_cfg = rule["neutral_n"]
    pe_cfg = rule["earth_pe"]
    par = int(phase_parallel)
    if par < 1:
        raise ValueError("phase_parallel 必须为正整数")

    segments = [
        {
            "id": f"{cabinet}_ABC",
            "cabinet": cabinet,
            "category": "相排",
            "phase": "ABC",
            "material": "铜",
            "width_mm": phase_width_mm,
            "thickness_mm": phase_thickness_mm,
            "length_m": p_cfg["length_per_phase_m"],
            "pieces": p_cfg.get("phases", 3),
            "parallel": par if p_cfg.get("parallel_multiplier", True) else 1,
            "status": rule.get("status", "估算"),
            "basis": f"{rule['name']}预设：每相{p_cfg['length_per_phase_m']}m×{p_cfg.get('phases', 3)}相×{par}拼",
        }
    ]

    for code, cfg, explicit, cat in (
        ("N", n_cfg, n_spec, "N排"),
        ("PE", pe_cfg, pe_spec, "PE排"),
    ):
        if explicit is not None:
            w, t = explicit
            basis = f"{rule['name']}预设长度{cfg['length_m']}m；截面按图纸规格 TMY-{w}×{t}"
        else:
            w, t, desc = _pick_half_spec(phase_width_mm, phase_thickness_mm, par)
            basis = f"{rule['name']}预设长度{cfg['length_m']}m；图纸未标截面，{desc}"
        segments.append({
            "id": f"{cabinet}_{code}",
            "cabinet": cabinet,
            "category": cat,
            "phase": code,
            "material": "铜",
            "width_mm": float(w),
            "thickness_mm": float(t),
            "length_m": cfg["length_m"],
            "pieces": cfg.get("pieces", 1),
            "parallel": cfg.get("parallel", 1),
            "status": rule.get("status", "估算"),
            "basis": basis,
        })

    doc = {"voltage_class": "低压", "complete": False, "segments": segments}
    res = calculate(doc)
    res["preset_id"] = preset_id
    res["preset_name"] = rule["name"]
    return res


def calculate(doc):
    segments = doc.get("segments")
    if not isinstance(segments, list) or not segments:
        raise ValueError("必须提供非空 segments；未知段不能按零计入")
    if doc.get("voltage_class") != "低压":
        raise ValueError("本计算仅适用于低压，需明确 voltage_class=低压")
    seen, result, totals = set(), [], defaultdict(lambda: [Decimal(0), Decimal(0)])
    for s in segments:
        ident = str(s.get("id", "")).strip()
        if not ident or ident in seen:
            raise ValueError("每段必须提供唯一 id")
        seen.add(ident)
        if s.get("status") not in ("已确认", "估算") or not str(s.get("basis", "")).strip():
            raise ValueError(f"{ident}: 必须填写状态及依据")
        if s.get("material") != "铜" or not s.get("category") or not s.get("cabinet") or not s.get("phase"):
            raise ValueError(f"{ident}: 必须填写铜材、用途、柜号或公共项及相别")

        def number(key):
            try:
                v = Decimal(str(s[key]))
            except (KeyError, InvalidOperation):
                raise ValueError(f"{ident}: 缺少有效 {key}")
            if not v.is_finite() or v <= 0:
                raise ValueError(f"{ident}: {key} 必须大于零")
            return v

        width, thick, length, count, strands = [
            number(k) for k in ("width_mm", "thickness_mm", "length_m", "pieces", "parallel")
        ]
        if count != count.to_integral() or strands != strands.to_integral():
            raise ValueError(f"{ident}: 件数和并联片数必须为整数")
        net = length * count * strands
        weight = width * thick * net * Decimal("0.00896")
        key = (str(width.normalize()), str(thick.normalize()))
        totals[key][0] += net
        totals[key][1] += weight
        result.append({**s, "net_length_m": float(net), "weight_kg": float(weight)})

    return {
        "voltage_class": "低压",
        "segments": result,
        "by_spec": [
            {"spec": f"TMY-{w}×{t}", "net_length_m": float(v[0]), "weight_kg": float(v[1])}
            for (w, t), v in totals.items()
        ],
        "total_weight_kg": float(sum((v[1] for v in totals.values()), Decimal(0))),
        "complete": doc.get("complete") is True,
        "warning": "计算仅覆盖已输入段；未输入段、损耗及排样不含在内，选型和温升须另核。",
    }


def _parse_spec_arg(s):
    if not s:
        return None
    parts = s.lower().replace("×", "x").replace("*", "x").split("x")
    if len(parts) != 2:
        raise ValueError(f"规格格式应为 宽x厚（如 50x10），实际: {s}")
    return float(parts[0]), float(parts[1])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", nargs="?", help="分段 JSON 文件（使用 --preset 时可省略）")
    p.add_argument("--out", required=True, help="输出 JSON 路径")
    p.add_argument("--preset", help="使用企业典型柜型预设 ID（见 references/copper_preset_rules.json）")
    p.add_argument("--cabinet", default="AA1", help="预设模式下的柜号")
    p.add_argument("--phase-spec", help="相排宽x厚（mm），如 100x10")
    p.add_argument("--parallel", type=int, default=1, help="相排并联片数（单拼=1，双拼=2）")
    p.add_argument("--n-spec", help="可选：图纸明确的 N 排规格（宽x厚）；省略则自动取相排总截面积的 1/2")
    p.add_argument("--pe-spec", help="可选：图纸明确的 PE 排规格（宽x厚）；省略则自动取相排总截面积的 1/2")
    a = p.parse_args()

    try:
        if a.preset:
            if not a.phase_spec:
                raise ValueError("使用 --preset 时必须提供 --phase-spec（如 100x10）")
            pw, pt = _parse_spec_arg(a.phase_spec)
            res = build_from_preset(
                preset_id=a.preset,
                cabinet=a.cabinet,
                phase_width_mm=pw,
                phase_thickness_mm=pt,
                phase_parallel=a.parallel,
                n_spec=_parse_spec_arg(a.n_spec),
                pe_spec=_parse_spec_arg(a.pe_spec),
            )
            write_json(a.out, res)
        else:
            if not a.input:
                raise ValueError("请提供分段 JSON 文件路径，或使用 --preset 模式")
            write_json(a.out, calculate(read_json(a.input)))
    except ValueError as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    setup_stdout()
    main()
