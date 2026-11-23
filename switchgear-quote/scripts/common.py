"""switchgear-quote 公共工具。"""
import json
import os
import re
import sys

# ---------- 型号归一化 ----------

_SEP = re.compile(r"[\s\-_·]+")
_TIMES = re.compile(r"[×xX*✕]")


def norm_model(s):
    """型号归一化：统一乘号、大写、去空格与多余分隔符。"""
    if not s:
        return ""
    s = str(s).strip()
    s = _TIMES.sub("×", s)
    s = _SEP.sub("", s)
    return s.upper()


def norm_name(s):
    if not s:
        return ""
    return re.sub(r"\s+", "", str(s))


def num(x, default=0.0):
    if x is None or x == "":
        return default
    try:
        return float(str(x).replace(",", "").replace("，", ""))
    except Exception:
        return default


def clean_money(x):
    """保留两位小数，None 返回 None（不写 0，避免把"未报价"变成"免费"）。"""
    if x is None or x == "":
        return None
    return round(float(x), 2)


# ---------- IO ----------

def setup_stdout():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _sanitize(obj):
    """清掉 DXF 里常见的非法 UTF-16 代理字符，否则 json.dump 会抛 surrogates not allowed。"""
    if isinstance(obj, str):
        return obj.encode("utf-8", "ignore").decode("utf-8")
    if isinstance(obj, list):
        return [_sanitize(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_sanitize(x) for x in obj)
    if isinstance(obj, dict):
        return {_sanitize(k): _sanitize(v) for k, v in obj.items()}
    return obj


def write_json(path, data):
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(_sanitize(data), f, ensure_ascii=False, indent=2)
    return path


def ensure_dir(path):
    if path:
        os.makedirs(path, exist_ok=True)
    return path


# ---------- 柜型 ----------

HV_KEYS = ["KYN28", "KYN61", "XGN", "HXGN", "SF6", "环网柜", "10KV", "35KV",
           "12KV", "24KV", "40.5KV", "中置柜", "手车柜", "固定柜"]
LV_KEYS = ["GGD", "GCK", "GCS", "MNS", "XL-21", "XL21", "PZ30", "PZ-30",
           "0.4KV", "400V", "380V", "低压", "抽屉柜", "动力柜", "照明箱",
           "配电箱", "双电源箱", "控制箱"]


def detect_voltage_class(text):
    """返回 '高压' / '低压' / '未知'。"""
    up = (text or "").upper()
    hv = sum(1 for k in HV_KEYS if k in up)
    lv = sum(1 for k in LV_KEYS if k in up)
    if hv > lv:
        return "高压"
    if lv > hv:
        return "低压"
    return "未知"


# ---------- 柜体尺寸 ----------

_SIZE_RE = re.compile(r"(\d{3,4})\s*[×xX*✕]\s*(\d{3,4})\s*[×xX*✕]\s*(\d{3,4})")
_LABELED_RE = re.compile(
    r"[（(]?\s*[Ww宽]\s*[:：]?\s*(\d{3,4}).{0,12}?[Hh高]\s*[:：]?\s*(\d{3,4}).{0,12}?[Dd深]\s*[:：]?\s*(\d{3,4})"
)
_MM_RE = re.compile(r"(mm|毫米)", re.I)


def parse_cabinet_size(lines):
    """从文本行里找柜体尺寸，返回 (宽, 高, 深, 依据) 或 None。

    国内习惯 宽×高×深；带 W/H/D 标签的直接按标签取。
    """
    for ln in lines:
        m = _LABELED_RE.search(ln)
        if m:
            w, h, d = (int(g) for g in m.groups())
            return (w, h, d, "带W/H/D标签")
    for ln in lines:
        m = _SIZE_RE.search(ln)
        if m:
            a, b, c = (int(g) for g in m.groups())
            # 高度通常最大；若第二个不是最大，按 宽×深×高 重排
            if b >= a and b >= c:
                return (a, b, c, "宽×高×深")
            if c >= a and c >= b:
                return (a, c, b, "宽×深×高(已重排)")
            return (a, b, c, "原样")
    return None


# ---------- 铜排 ----------

# (额定电流上限 A, 规格, 单根截面积 mm²)
COPPER_TABLE = [
    (250, "TMY-30×4", 120),
    (400, "TMY-40×5", 200),
    (630, "TMY-50×5", 250),        # 500-630A
    (800, "TMY-50×6", 300),        # 630-800A
    (1000, "TMY-50×10", 500),      # 1000A
    (1250, "TMY-80×8", 640),       # 1250A
    (1600, "TMY-80×10", 800),      # 1600A
    (2000, "TMY-100×10", 1000),    # 2000A
    (2500, "TMY-125×10", 1250),    # 2500A
    (3200, "TMY-2×(125×10)", 2500),  # 双拼，载流量×1.5
]

# 统一与 references/铜排计算规则_统一口径.md 及 scripts/copper_segments.py 保持一致（ρ=8.96 g/cm³）
COPPER_DENSITY = 8.96  # g/cm³


def copper_spec_by_current(current):
    for limit, spec, area in COPPER_TABLE:
        if current <= limit:
            return spec, area
    return COPPER_TABLE[-1][1], COPPER_TABLE[-1][2]


def copper_weight_kg(length_m, area_mm2, strands=1):
    """长度(m) × 截面积(mm²) → kg。kg = 8.96 * L * A / 1000 * 股数"""
    return round(COPPER_DENSITY * length_m * area_mm2 * strands / 1000, 2)


# ---------- 坐标聚行公共工具 ----------

def group_text_rows(items, tol=None, y_desc=True):
    """按 y 坐标容差将同水平线文字聚合成行，支持跨格式（DXF/PDF/OCR）复用。

    y_desc=True 用于 CAD 坐标系（y 向上增大）；y_desc=False 用于 PDF/图像坐标系（y 向下增大）。
    """
    if not items:
        return []
    if tol is None:
        hs = sorted(float(x.get("h") or x.get("size") or 0) for x in items if (x.get("h") or x.get("size") or 0) > 0)
        med_h = hs[len(hs) // 2] if hs else 10.0
        tol = max(3.0, med_h * 0.6)

    ordered = sorted(items, key=lambda d: (-d["y"] if y_desc else d["y"], d["x"]))
    groups, cur, cur_y = [], [], None
    for it in ordered:
        if cur_y is None or abs(it["y"] - cur_y) <= tol:
            cur.append(it)
            if cur_y is None:
                cur_y = it["y"]
        else:
            groups.append(cur)
            cur = [it]
            cur_y = it["y"]
    if cur:
        groups.append(cur)

    out = []
    for g in groups:
        g = sorted(g, key=lambda d: d["x"])
        row = {
            "y": g[0]["y"],
            "x": g[0]["x"],
            "text": " ".join(x["text"] for x in g if x.get("text")),
            "parts": [x["text"] for x in g if x.get("text")],
        }
        if "page" in g[0]:
            row["page"] = g[0]["page"]
        if "layout" in g[0]:
            row["layout"] = g[0]["layout"]
        if any("conf" in x for x in g):
            row["conf"] = round(min(float(x.get("conf", 1.0)) for x in g), 3)
        out.append(row)
    return out


# ---------- 输出 ----------

def banner(msg):
    print(f"\n=== {msg} ===")
