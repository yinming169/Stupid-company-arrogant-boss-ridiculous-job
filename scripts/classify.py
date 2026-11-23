"""识别引擎：从提取结果中认出元器件型号、数量、柜体尺寸、柜型、铜排需求。

修复重点：
1. 消费矢量 PDF 抽取出的结构化表格（extract["tables"]），直接提取材料表中的名称/型号/单位/数量；
2. 消费 DXF 图块 ATTRIB 属性，不再丢弃块属性型号；
3. 取消硬编码中文图层白名单门禁：若存在电气中文图层则优先使用，否则使用全部非排除图层（兼容 0 层/英文图层）；
4. 动态按图幅/中位字高计算图块搜索半径，且严格按 Layout 隔离跨空间距离匹配；
5. 图块识别路径保留 raw_text 原文，修复塑壳 In= 电流与软启/变频适配电机功率 XkW 丢失的 P0 Bug；
6. 补全贵单位参考表高频型号（GSB2/GSM2/GSC1/JRS4/IPE300/MD580/XJ9100/CL2-523/CR-MX/AC30 等），修正 NH40 误判与重复正则。
"""
import argparse
import re

from common import (copper_spec_by_current, copper_weight_kg, detect_voltage_class,
                    parse_cabinet_size, read_json, setup_stdout, write_json)

# ---------------- 元器件型号模式库 ----------------
# 每条: (类别, 名称, 正则, 单位)
# 正则只匹配"型号前缀+参数"，向右扩展由 _expand 负责
PATTERNS = [
    ("断路器", "微型断路器",
     r"(?:MCB(?!C)|GSB2-?\d+|iC65[A-Z]{0,3}|C65[A-Z]{0,3}|EA9[A-Z]{0,3}|CH3[A-Z]?-\d+|SH20\d|GSH20\d|S20\d|DZ47[A-Z]{0,3}|NXB-?\d+|CDB[6A]?[A-Z]?|5SJ\d+|5SY\d+|iDPN[NV]?|C120[A-Z]?|A9[A-Z]?\d*)",
     "只"),
    ("断路器", "塑壳断路器",
     r"(?:MCCB|GSM2-?\d+[A-Z]?|CM[135][A-Z]?-\d+|NSX\d+[A-Z]?|NSE\d+[A-Z]?|EZD\d+[A-Z]?|CVS\d+[A-Z]?|XT[1-4][A-Z]?\d*|Tmax\s?X?T?\d*|CDM[13][A-Z]?-\d+|NM1-\d+|NXM-\d+|DZ20[YJ]?-\d+|NS\d{2,3}[A-Z]?)",
     "只"),
    ("断路器", "框架断路器",
     r"(?:ACB|CW[123]-\d+|E[1-6][A-Z]?\s?\d{3,4}|MVS\d+|MT\d+[A-Z]?|NA1-\d+|DW45-\d+|DW15-\d+|DW10-\d+|DW16-\d+|DW17-\d+|IZM\d+)",
     "台"),
    ("接触器", "交流接触器",
     r"(?:GSC1-?\d+|LC1[DK]\d+|LC2[DK]\d+|AX\d+|AF\d+|A\d{3}(?![0-9])|CJX2-?\d+|CJ20-\d+|NXC-?\d+|3RT\d+|3TF\d+)",
     "只"),
    ("继电器", "热过载继电器",
     r"(?:JRS4\b|LRD\d+|LRE\d+|LR3D\d+|TA\d+DU|TA25DU|NR2-?\d+|NR4-\d+|JR36-\d+|3RU\d+)",
     "只"),
    ("继电器", "中间继电器",
     r"(?:CR-MX\d+[A-Z0-9]*|RXM\d+[A-Z]*|RXG\d+|CR-M\d+|MY\d+[A-Z]?|LY\d+[A-Z]?|3TH\d+|JZX-?\d+)",
     "只"),
    ("控制电器", "指示灯",
     r"(?:CJK22-DP|CL2-523[A-Z]?|AD16-\d+[A-Z]*|ND16-\d+[A-Z]*|XB2-[A-Z]+\d+)",
     "只"),
    ("控制电器", "电位器",
     r"(?:LA42DWQ-?\d+|WXD\d+-?\d*|RV24YN\d*)",
     "只"),
    ("控制电器", "按钮",
     r"(?:CJK22-[A-Z]+|LA\d+[A-Z]*-?[A-Z]?|XB2-[A-Z]+\d+)",
     "只"),
    ("控制电器", "万能转换开关",
     r"(?:LW\d+[A-Z]?-?\d*|K1-\d+)",
     "只"),
    ("控制电器", "端子",
     r"(?:UK\d+(?:\.\d+)?[A-Z]*|SAK\d+[A-Z]*|TBR\d+)",
     "个"),
    ("控制电器", "插座",
     r"(?:AC30\b)",
     "只"),
    ("测量与控制", "温度控制器",
     r"(?:TL5K[A-Z]?-?[A-Z0-9]*|WK-?\d+|KTS\d+)",
     "套"),
    ("测量与控制", "电子表",
     r"(?:PZ\d+[A-Z]?|6C2-[A-Z]+)",
     "只"),
    ("测量与控制", "信号变送器",
     r"(?:BM-[A-Z]+/?[A-Z]*|MINI MCR-[A-Z0-9-]+)",
     "只"),
    ("开关", "双电源自动转换开关",
     r"(?:WTS-[A-Z]?\d+[A-Z/]*|WATSN[A-Z]?-?\d+|CAP1-\d+|QTS\d+|ATS\d+)",
     "台"),
    ("开关", "隔离开关",
     r"(?:NH40-\d+|INT\d+[A-Z/]*|OT\d+[A-Z]*|INS\d+|HD\d+-\d+|HS\d+-\d+|QSA\d+|WG\d+|HR\d+-\d+)",
     "只"),
    ("互感器", "电流互感器",
     r"(?:LMZ[J1]?-?\d*[A-Z]*|LZZBJ\d+-\d+|BH-?\d+(?:\.\d+)?[ⅠⅡI]*|SDH-?\d+|AKH-?\d+|CT\s?\d+/\d+)",
     "只"),
    ("仪表", "多功能电力仪表",
     r"(?:XJ9100[A-Z]?|KWH\+?|PMC\d+[A-Z]*|ACR\d+[A-Z]*|AEM\d+|DTSD\d+|DTS\d+|PD\d{3})",
     "台"),
    ("保护", "马达保护器",
     r"(?:ST5\d{2}|MPR-?\d+|PMC-?\d{3}|3UF\d+|EOCR[A-Z]*|LDS-?\d+|EMR-?\d+)",
     "只"),
    ("保护", "浪涌保护器",
     r"(?:OVR\s?\d*[A-Z]*|LiGZ[A-Z0-9]*|LiD\d+X?\d*|D40X?\d*|SPD(?:-[A-Z0-9/]+|\d*)|FLT-?\d+)",
     "套"),
    ("保护", "熔断器",
     r"(?:RT18-?\d+[A-Z]?|RT16-?\d+|NT\d+|RL\d+-\d+|FUSE\s?\d+)",
     "只"),
    ("补偿", "电力电容器",
     r"(?:BSMJ[\d\.\-]+|BKMJ[\d\.\-]+|BZMJ[\d\.\-]+|RMF\d+)",
     "只"),
    ("启动", "软启动器",
     r"(?:JJR\d+|STR\d+|ATS48D\d+|SS\d+)",
     "台"),
    ("变频", "变频器",
     r"(?:IPE\d+-[\d-]+|MD\d+-[A-Z0-9]+|ATV\d+[A-Z]*|FR-[A-Z]?\d+|ACS\d+|MM\d+|VFD\d+)",
     "台"),
]

# ---------------- 四类元器件的标准型号写法（用户规则表定稿） ----------------
STANDARD_MODELS = {
    "变频器": {
        "model": "V/F控制。过载能力150%，持续时间60s。额定输入输出电压/频率：AC 0-400V三相电压，频率0~60Hz。绝缘电压AC690V。二次控制回路工作电压AC220V。电机调速范围0-6000转。防护等级：IP20，柜内壁挂安装。选配2路4-20mA输入信号，选配2路4-20mA输出信号。选配操作器柜门嵌入式套件+中文液晶面板。",
        "note": "一个变频器配4个中间继电器、2个保险丝、30个UK3.0端子、3个CJK22-DP指示灯、2个信号变送器",
    },
    "马达保护器": {
        "model": "额定电流参考功率的2.5倍。电源电压：AC220V。含零序互感器。过载保护：指定脱扣等级（Class 20）。堵转保护：设定电流倍数（4-8倍In）和动作时间0.2s。不平衡/断相保护：设定不平衡度阈值（>40%）和动作时间。接地/漏电保护：设定动作电流值（0.1A,0.3A,1A）和时间。欠载保护：设定电流百分比（40%In）和动作延时。控制输出：继电器输出容量（用于控制接触器），几组常开/常闭点。通信接口：Profibus-DP。显示与操作：本地数码管/LCD显示单元，带按键编程。模拟量输出：4-20mA电流输出，对应实际电流。故障记录：记录历史故障信息。结构形式：分体式（显示单元与电流互感器分离）。",
        "note": "一个马保配4个中间继电器、4个保险丝、25个UK3.0端子、2个CJK22-DP指示灯、对应塑壳断路器含报警辅助点和合闸辅助点",
    },
    "软启动器": {
        "model": "额定工作电压：AC380V（常规）。控制电源：AC220V/AC380V/DC24V。结构形式：旁路外置。防护等级：IP20（柜内）。安装方式：柜装式IP3X。启动方式：电压斜坡/限流启动/转矩控制。停车方式：自由停车/软停车/泵控停车（防水锤）。模拟量：4～20mA（调速/限流）。通讯接口：RS485-Modbus。过流、过载、缺相、相序保护。过压、欠压、过热保护。堵转、短路、三相不平衡保护。本地显示面板。",
        "note": "一个软启动器配4个中间继电器、2个保险丝、30个UK3.0端子、3个CJK22-DP指示灯、2个信号变送器",
    },
    "多功能电力仪表": {
        "model": "多功能表。3*AC400V三相四线，辅助电源AC220V。壁挂安装，外径96*96，安装开孔91*91。全电量测量（电压、电流、有功功率、无功功率、功率因素等）。采样精度0.5级，数据采集完整性率≧99%。通过酸雾实验并提供型式试验报告复件。通信规约modbus rtu。",
        "note": "配4个熔断器",
    },
    "温度控制器": {
        "model": "TL5K-S1TC+温度传感器",
        "note": "含温控器、温湿度控制器。每一台电容柜都有一只",
    },
    "信号变送器": {
        "model": "BM-DI/II AC230V 1路4-20mA输入 2路4-20mA输出",
        "note": "信号放大器、隔离变送器",
    },
}


def _power_prefix(line):
    """从图纸标注提取电机功率，生成型号前缀：适配电机功率 7.5kW。
    严格区分“电机功率/适配电机功率”与设备自身额定功率，不混同。
    """
    m = re.search(r"(?:适配电机功率|电机功率|Pe)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*[kK][wW]", str(line or ""))
    return f"适配电机功率 {m.group(1)}kW。" if m else ""


def spd_rule_model(model):
    """浪涌按规则表：SPD-T1/SR/4P（配 SCB 后备保护）。"""
    m = re.search(r"T(\d)", str(model or ""), re.I)
    t = m.group(1) if m else "2"
    return f"SPD-T{t}/SR/4P（配 SCB 后备保护）"


BRANDS = [
    ("GSB2", "国产"), ("GSM2", "国产"), ("GSC1", "国产"), ("JRS4", "国产"),
    ("IPE", "英威腾"), ("MD580", "汇川"), ("XJ9100", "许继"),
    ("iC65", "施耐德"), ("C65", "施耐德"), ("EA9", "施耐德"), ("NSX", "施耐德"),
    ("NSE", "施耐德"), ("EZD", "施耐德"), ("CVS", "施耐德"), ("LC1", "施耐德"),
    ("LC2", "施耐德"), ("LRD", "施耐德"), ("LRE", "施耐德"), ("RXM", "施耐德"),
    ("INT", "施耐德"), ("WTS", "施耐德万高"), ("WATSN", "施耐德万高"),
    ("ATV", "施耐德"), ("MVS", "施耐德"), ("MT", "施耐德"),
    ("SH20", "ABB"), ("GSH20", "ABB"), ("S20", "ABB"), ("XT1", "ABB"),
    ("XT2", "ABB"), ("XT3", "ABB"), ("XT4", "ABB"), ("Tmax", "ABB"),
    ("AX", "ABB"), ("AF", "ABB"), ("TA", "ABB"), ("CR-M", "ABB"), ("OT", "ABB"),
    ("5SJ", "西门子"), ("5SY", "西门子"), ("3RT", "西门子"), ("3TF", "西门子"),
    ("3RU", "西门子"), ("3TH", "西门子"),
    ("NXB", "正泰"), ("NXC", "正泰"), ("NR2", "正泰"), ("NM1", "正泰"),
    ("NXM", "正泰"), ("DZ47", "正泰"), ("CJX2", "正泰"), ("RT18", "正泰"),
    ("BSMJ", "正泰"), ("PZ", "正泰"),
    ("CDM", "德力西"), ("CDB", "德力西"), ("CJ20", "德力西"),
    ("CM1", "常熟开关"), ("CM3", "常熟开关"), ("CM5", "常熟开关"),
    ("CW1", "常熟开关"), ("CW2", "常熟开关"), ("CW3", "常熟开关"),
    ("NA1", "人民电器"), ("DW45", "人民电器"),
    ("LMZ", "国产"), ("BH-", "国产"),
]

UNIT_WORDS = ("只", "台", "个", "套", "块", "根", "组", "件")

CABINET_RE = re.compile(
    r"^\s*(?:([A-Z]{1,4}[-]?\d{1,3})|(\d{1,2})\s*#\s*(?:柜|箱)?|([A-Z]{1,3}\d{1,3})柜)\s*$"
)

_ELEM_CODE = re.compile(
    r"^(?:KA|KM|KT|KV|SB|SA|SQ|SE|SF|HG|HR|HW|HL|HY|GN|QF|QS|QC|FU|FA|TA|CT|PT|TV|"
    r"DI|DO|AI|AO|PI|PO|WK|WL|WN|GND|AK|BT|BR|WS|WT|WH|AC|DC|EL|PG|PS|PU|QC)\d",
    re.I,
)
_SINGLE_LETTER = re.compile(r"^[A-Z]\d{1,3}$", re.I)


def _is_cabinet_code(code):
    if not code:
        return False
    if _ELEM_CODE.match(code) or _SINGLE_LETTER.match(code):
        return False
    return not find_models(code)


def detect_brand(model):
    up = model.upper()
    for p, b in BRANDS:
        if up.startswith(p.upper()):
            return b
    return ""


_SPEC_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9/\-\.×]{1,10}")


def _is_spec_token(tok):
    has_a = any(c.isalpha() and c.isascii() for c in tok)
    has_d = any(c.isdigit() for c in tok)
    return has_a and has_d and len(tok) <= 10


_LOOP_TAG = re.compile(r"^W[KL]\d*$", re.I)
_SHORT_LOOP_TAG = re.compile(r"^(?:AJ|KM|KA|SB|QF|QS|FU|HL|HG|HR|TA|CT|PT|DI|DO|AI|AO)\d{1,2}$", re.I)
_CURRENT_ONLY = re.compile(r"^\d{1,4}\s*A$", re.I)
_NEW_MODEL_LIKE = re.compile(r"^[A-Z]{2,}\d*[A-Z]?[-\s]")


def _starts_another_model(tok):
    for _cat, _name, pat, _unit in PATTERNS:
        if re.match(pat, tok, re.I):
            return True
    return bool(_NEW_MODEL_LIKE.match(tok))


def _expand(text, start, end, max_chars=26):
    out = text[start:end]
    i = end
    while i < len(text) and len(out) < max_chars:
        ch = text[i]
        if ch in " \t":
            m = _SPEC_TOKEN.match(text, i + 1)
            if not m:
                break
            tok = m.group(0)
            if _LOOP_TAG.match(tok) or _SHORT_LOOP_TAG.match(tok):
                break
            if _CURRENT_ONLY.match(tok) and re.search(r"\d+\s*A", out):
                break
            if _starts_another_model(tok):
                break
            if _is_spec_token(tok) and len(out) + 1 + len(tok) <= max_chars:
                out += " " + tok
                i = m.end()
                continue
            break
        if ch in "-/×xX*." or ch.isalnum():
            out += ch
            i += 1
            continue
        break
    return out.strip()


_GUID_LIKE = re.compile(r"^[0-9a-f]{2,}-[0-9a-f]{2,}(?:-[0-9a-f]{2,}){2,}$", re.I)


def find_models(line):
    if _GUID_LIKE.match(line.strip()):
        return []
    found, used = [], []
    for cat, name, pat, unit in PATTERNS:
        for m in re.finditer(pat, line, re.I):
            s, e = m.span()
            if any(s < ue and e > us for us, ue in used):
                continue
            model = _expand(line, s, e)
            if len(model) < 3:
                continue
            e2 = s + len(model)
            if cat == "互感器":
                m2 = re.match(r"\s+(\d{1,5}/\d{1,2})\b", line[e2:])
                if m2:
                    model += " " + m2.group(1)
                    e2 += len(m2.group(0))
            used.append((s, e2))
            found.append((cat, name, model, unit, s, e2))
    found.sort(key=lambda x: x[4])
    return found


def guess_qty(line, span_end, unit):
    tail = line[span_end:]
    m = re.search(r"(\d{1,3})\s*(" + "|".join(UNIT_WORDS) + ")", tail)
    if m:
        return int(m.group(1)), "high"
    m = re.search(r"^\D{0,8}?(\d{1,3})\b", tail)
    if m:
        return int(m.group(1)), "medium"
    return 1, "low"


_CAB_CODE_RE = re.compile(r"\b([A-Z]{1,4}-?\d{1,3})\b")


def _guess_cabinet_id(lines):
    for ln in lines[:40]:
        if "柜" not in ln and "箱" not in ln:
            continue
        m = _CAB_CODE_RE.search(ln.upper())
        if m:
            code = m.group(1)
            if (not re.match(r"^(KYN|XGN|GGD|GCK|GCS|MNS|XL|PZ|HXGN)", code)
                    and _is_cabinet_code(code)):
                return code
    return ""


def split_cabinets(rows):
    cabinets, cur = [], None
    for r in rows:
        txt = r.get("text", "").strip()
        if not txt:
            continue
        m = CABINET_RE.match(txt)
        if m and len(txt) <= 10:
            cid = (m.group(1) or m.group(3) or (m.group(2) + "#柜")).replace(" ", "")
            if _is_cabinet_code(cid):
                cur = {"id": cid, "rows": []}
                cabinets.append(cur)
                continue
        if cur is None:
            cur = {"id": "全部", "rows": []}
            cabinets.append(cur)
        cur["rows"].append(r)
    return cabinets or [{"id": "全部", "rows": rows}]


# ---------------- 路径 0（PDF 结构化表格提取） ----------------

def extract_from_tables(extract, default_cab="全部"):
    """解析矢量 PDF 抽取的表格（pdfplumber tables），高置信度提取型号与数量。"""
    tables = list(extract.get("tables") or [])
    for f in extract.get("files") or []:
        for tb in f.get("tables") or []:
            if tb not in tables:
                tables.append(tb)
    if not tables:
        return []

    items = []
    for tb in tables:
        trows = tb.get("rows") or []
        if len(trows) < 2:
            continue
        # 定位表头行
        hdr_idx, col_map = None, {}
        for idx, r in enumerate(trows[:4]):
            joined = "".join(str(c or "") for c in r)
            if any(k in joined for k in ("型号", "规格", "名称")) and any(k in joined for k in ("数量", "单位", "型号", "规格")):
                hdr_idx = idx
                for ci, cell in enumerate(r):
                    s = re.sub(r"\s+", "", str(cell or ""))
                    if "柜号" in s or "位号" in s or "箱号" in s:
                        col_map["cabinet"] = ci
                    elif "名称" in s:
                        col_map["name"] = ci
                    elif "型号" in s or "规格" in s:
                        col_map["model"] = ci
                    elif "单位" in s:
                        col_map["unit"] = ci
                    elif "数量" in s:
                        col_map["qty"] = ci
                break
        if hdr_idx is None or "model" not in col_map:
            continue

        cur_cab = default_cab
        for r in trows[hdr_idx + 1:]:
            if not r:
                continue
            model_txt = str(r[col_map["model"]] or "").strip() if col_map["model"] < len(r) else ""
            name_txt = str(r[col_map["name"]] or "").strip() if "name" in col_map and col_map["name"] < len(r) else ""
            if "cabinet" in col_map and col_map["cabinet"] < len(r):
                ct = str(r[col_map["cabinet"]] or "").strip()
                if ct and _is_cabinet_code(ct):
                    cur_cab = ct
            if not model_txt:
                continue
            hits = find_models(model_txt)
            if not hits:
                continue
            qty_val, qty_conf = 1, "low"
            if "qty" in col_map and col_map["qty"] < len(r):
                qs = str(r[col_map["qty"]] or "").strip()
                qm = re.search(r"(\d+(?:\.\d+)?)", qs)
                if qm:
                    qv = float(qm.group(1))
                    qty_val = int(qv) if qv.is_integer() else qv
                    qty_conf = "high"
            unit_cell = str(r[col_map["unit"]] or "").strip() if "unit" in col_map and col_map["unit"] < len(r) else ""
            full_line = f"{name_txt} {model_txt}".strip()
            for cat, std_name, model, std_unit, _, _ in hits:
                items.append({
                    "cabinet": cur_cab,
                    "category": cat,
                    "name": std_name,
                    "model": model,
                    "brand": detect_brand(model),
                    "unit": unit_cell or std_unit,
                    "qty": qty_val,
                    "qty_conf": qty_conf,
                    "source": "PDF材料表",
                    "raw_text": full_line,
                    "evidence": f"PDF第{tb.get('page', '?')}页表: {full_line[:70]}",
                })
    return merge_duplicates(items)


# ---------------- 路径 1：原理图图块识别 ----------------

ELEC_LAYER_KEYS = ("系统", "原理", "控制", "电气", "ELEC", "POWER", "SCHEM", "SYM", "CIRCUIT")
EXCLUDE_LAYER_KEYS = ("平面", "导线", "图框", "轴线", "COLUMN", "AXIS", "BXT",
                      "DIM", "标注", "填充", "HATCH", "DEFPOINTS", "BORDER", "TITLE")


def _collect(extract, key):
    files = extract.get("files")
    if files:
        out = []
        for f in files:
            out.extend(f.get(key, []))
        return out
    return list(extract.get(key, []))


_CT_RATIO = re.compile(r"^\d{2,5}\s*/\s*\d{1,2}$")


def _auto_max_dist(texts, inserts, default_dist=1200.0):
    """依据中位字高与图幅动态估算图块-文字匹配半径，兼容 1:1 与 1:100 图纸。"""
    hs = sorted(float(t.get("h") or 0) for t in texts if float(t.get("h") or 0) > 0)
    if hs:
        med_h = hs[len(hs) // 2]
        # 字高约 2.5~5（1:1 图纸）→ 半径 ~60~150；字高约 250~350（1:100 图纸）→ 半径 ~1000~1400
        return max(40.0, min(2500.0, med_h * 4.5))
    return default_dist


def extract_by_blocks(extract, max_dist=None):
    """按图块识别元器件（支持 ATTRIB 属性 + 英文图层自适应 + Layout 隔离 + 保留 raw_text）。"""
    inserts = _collect(extract, "inserts")
    texts = _collect(extract, "texts")
    if not inserts:
        return [], {"blocks": 0, "matched": 0, "reason": "无图块"}

    # 图层筛选：若存在命中的电气图层优先用；否则退回全部非排除图层（解决 0 层/英文层 0 命中）
    def _not_excluded(ins):
        lay = str(ins.get("layer", "")).upper()
        return not any(k.upper() in lay for k in EXCLUDE_LAYER_KEYS)

    # 保留所有非排除图层（兼容 0 层、英文层与中文电气层混用的真实 CAD 图纸）
    cand = [i for i in inserts if _not_excluded(i)]

    if max_dist is None:
        max_dist = _auto_max_dist(texts, inserts)

    text_models = {}
    for t in texts:
        key = t["text"]
        if key not in text_models:
            text_models[key] = find_models(key)

    # 按 Layout 分组文字与柜号标注，严禁跨图纸空间/模型空间混算坐标距离
    texts_by_layout = {}
    cabs_by_layout = {}
    for t in texts:
        if t.get("from_dim"):
            continue
        lay = t.get("layout", "Model")
        texts_by_layout.setdefault(lay, []).append(t)
        s = t["text"].strip()
        if len(s) <= 10:
            m = CABINET_RE.match(s)
            if m:
                cid = (m.group(1) or m.group(3) or (m.group(2) + "#柜")).replace(" ", "")
                if _is_cabinet_code(cid):
                    cabs_by_layout.setdefault(lay, []).append((t["x"], t["y"], cid))

    def _nearest_cab(ins):
        lay = ins.get("layout", "Model")
        marks = cabs_by_layout.get(lay) or []
        if not marks:
            return "全部"
        return min(marks, key=lambda c: (c[0] - ins["x"]) ** 2 + (c[1] - ins["y"]) ** 2)[2]

    items, matched, matched_blocks = [], 0, set()
    for ins in cand:
        # 优先消费图块自身 ATTRIB 属性
        attrib_joined = " ".join(str(v) for v in (ins.get("attribs") or {}).values() if v).strip()
        if attrib_joined:
            ahits = find_models(attrib_joined)
            if ahits:
                matched += 1
                matched_blocks.add(ins.get("block", ""))
                cat, name, model, unit, _, _ = ahits[0]
                items.append({
                    "cabinet": _nearest_cab(ins),
                    "category": cat, "name": name, "model": model,
                    "brand": detect_brand(model), "unit": unit,
                    "qty": 1, "qty_conf": "high",
                    "source": "原理图图块属性",
                    "raw_text": attrib_joined,
                    "evidence": f"图块属性 {ins['block']}@{ins['layer']}: {attrib_joined[:60]}",
                })
                continue

        lay = ins.get("layout", "Model")
        ltexts = texts_by_layout.get(lay) or []
        best, best_d = None, max_dist
        ratio, ratio_d = None, max_dist
        for t in ltexts:
            dx = t["x"] - ins["x"]
            dy = t["y"] - ins["y"]
            d = (dx * dx + dy * dy) ** 0.5
            if d >= max_dist:
                continue
            if text_models.get(t["text"]):
                if d < best_d:
                    best_d, best = d, t["text"]
            elif d < ratio_d and _CT_RATIO.match(t["text"].strip()):
                ratio_d, ratio = d, t["text"].strip()

        if best:
            matched += 1
            matched_blocks.add(ins.get("block", ""))
            cat, name, model, unit, _, _ = text_models[best][0]
            items.append({
                "cabinet": _nearest_cab(ins),
                "category": cat, "name": name, "model": model,
                "brand": detect_brand(model), "unit": unit,
                "qty": 1, "qty_conf": "high",
                "source": "原理图图块",
                "raw_text": best,
                "evidence": f"图块 {ins['block']}@{ins['layer']}: {best[:60]}",
            })
        elif ratio:
            matched += 1
            items.append({
                "cabinet": _nearest_cab(ins),
                "category": "互感器", "name": "电流互感器",
                "model": f"CT-{ratio}", "brand": "",
                "unit": "只", "qty": 1, "qty_conf": "medium",
                "source": "原理图图块",
                "raw_text": ratio,
                "evidence": f"图块 {ins['block']}@{ins['layer']} 变比 {ratio}",
            })

    items = merge_duplicates(items)
    return items, {
        "blocks": len(cand),
        "matched": matched,
        "total_inserts": len(inserts),
        "search_radius": round(max_dist, 1),
        "matched_blocks": sorted(matched_blocks),
    }


# ---------------- 型号规范化 ----------------

_SERIES_MAP = {
    # 微型断路器
    "GSB2": "MCB",
    "IC65N": "MCB", "IC65H": "MCB", "IC65L": "MCB", "IC65": "MCB",
    "C65N": "MCB", "C65H": "MCB", "C65": "MCB",
    "EA9": "MCB", "SH200": "MCB", "GSH200": "MCB", "S200": "MCB", "S20": "MCB",
    "5SJ": "MCB", "5SY": "MCB", "DZ47": "MCB", "NXB": "MCB", "CDB": "MCB",
    "IDPN": "MCB", "C120": "MCB", "A9": "MCB",
    # 塑壳断路器
    "GSM2": "MCCB",
    "CM1": "MCCB", "CM3": "MCCB", "CM5": "MCCB",
    "NSX": "MCCB", "NSE": "MCCB", "EZD": "MCCB", "CVS": "MCCB",
    "XT1": "MCCB", "XT2": "MCCB", "XT3": "MCCB", "XT4": "MCCB", "XT": "MCCB",
    "TMAX": "MCCB", "CDM1": "MCCB", "CDM3": "MCCB", "NM1": "MCCB",
    "NXM": "MCCB", "DZ20": "MCCB", "NS": "MCCB",
    # 框架断路器
    "CW1": "ACB", "CW2": "ACB", "CW3": "ACB",
    "MVS": "ACB", "MT": "ACB", "NA1": "ACB",
    "DW45": "ACB", "DW15": "ACB", "DW16": "ACB", "DW17": "ACB", "DW10": "ACB",
    "E1N": "ACB", "E2N": "ACB", "E2S": "ACB", "E3N": "ACB", "E3S": "ACB",
    "E4S": "ACB", "E6H": "ACB",
}
_SERIES_SORTED = sorted(_SERIES_MAP, key=len, reverse=True)

_RATING_LETTER = re.compile(r"(?<=\d)[MLH](?=/)")


def _strip_rating_letter(m):
    return _RATING_LETTER.sub("", m)


def to_generic_model(model):
    if not model:
        return model
    m = str(model).strip()
    up = m.upper()
    if up.startswith(("MCB", "MCCB", "ACB")):
        raw = m
    else:
        raw = m
        for series in _SERIES_SORTED:
            if up.startswith(series):
                rest = m[len(series):].lstrip("-— ").strip()
                tag = _SERIES_MAP[series]
                raw = f"{tag}-{rest}" if rest else tag
                break
    return _strip_rating_letter(raw)


def mccb_rule_model(line, base=""):
    """按用户规则表生成塑壳断路器完整写法（配电保护 / 电动机保护两种）。"""
    src = f"{line or ''} {base or ''}"
    m_in = (re.search(r"In\s*=\s*(\d{2,4})\s*A", src, re.I)
            or re.search(r"(\d{2,4})\s*A\b", src, re.I)
            or re.search(r"MCCB-(\d{2,4})", str(base or ""), re.I))
    in_val = m_in.group(1) if m_in else ""
    is_motor = bool(re.search(r"电动机保护|电机保护|马达保护", src))
    prot = "电动机保护" if is_motor else "配电保护"
    curve = "12-20倍In" if is_motor else "10-20倍In"
    m_p = re.search(r"/(\d)P", src, re.I) or re.search(r"\b([34])P\b", src, re.I)
    poles = (m_p.group(1) + "P") if m_p else "3P"
    in_part = f"In={in_val}A" if in_val else "In=待确认"
    return (f"MCCB/{poles} {in_part}。{prot} Ue=AC400V,Ui=AC690V。"
            f"Icu≧50kA。脱扣曲线 {curve}。固定式板前安装。")


def breaking_capacity(model):
    m = (model or "").upper()
    if "ACB" in m:
        mm = re.search(r"ACB-?\s*0*(\d+)", m)
        if mm:
            In = int(mm.group(1))
            return "Icu≧65kA" if In <= 2500 else "Icu≧85kA"
        return "Icu≧65kA"
    if "MCCB" in m:
        return "Icu≧50kA"
    if "MCB" in m:
        return "Icu≧10kA"
    return ""


def extract_items(extract):
    rows = extract.get("rows", [])
    lines = [r.get("text", "") for r in rows if r.get("text")]
    all_text = "\n".join(lines)

    block_hits = {}
    for ins in _collect(extract, "inserts"):
        blk = ins.get("block", "")
        if blk in block_hits:
            continue
        for cat, name, model, unit, _, _ in find_models(blk):
            block_hits[blk] = (cat, name, model, unit)
            break

    voltage = detect_voltage_class(all_text)
    size = parse_cabinet_size(lines)
    cabinets = split_cabinets(rows)
    if len(cabinets) == 1 and cabinets[0]["id"] == "全部":
        cid = _guess_cabinet_id(lines)
        if cid:
            cabinets[0]["id"] = cid
    default_cab = cabinets[0]["id"] if cabinets else "全部"

    items, warnings = [], []

    # 路径 0：PDF 结构化表格
    table_items = extract_from_tables(extract, default_cab=default_cab)

    # 路径 1（首选）：原理图图块识别
    block_items, bstats = extract_by_blocks(extract)

    # 路径 2（补充）：文字扫描
    text_items = []
    for cab in cabinets:
        for r in cab["rows"]:
            line = r.get("text", "")
            for cat, name, model, unit, s, e in find_models(line):
                qty, conf = guess_qty(line, e, unit)
                text_items.append({
                    "cabinet": cab["id"],
                    "category": cat,
                    "name": name,
                    "model": model,
                    "brand": detect_brand(model),
                    "unit": unit,
                    "qty": qty,
                    "qty_conf": conf,
                    "source": r.get("file", ""),
                    "raw_text": line,
                    "evidence": line[:80],
                })

    # 路径 3（兜底）：块名本身即型号（跳过已在图块路径匹配的块，避免重复计入未归柜项）
    matched_blk_set = set(bstats.get("matched_blocks") or [])
    block_name_items = []
    for blk in block_hits:
        if blk in matched_blk_set:
            continue
        cat, name, model, unit = block_hits[blk]
        cnt = sum(1 for ins in _collect(extract, "inserts") if ins.get("block") == blk)
        if cnt:
            block_name_items.append({
                "cabinet": cabinets[0]["id"] if len(cabinets) == 1 else "全部",
                "category": cat, "name": name, "model": model,
                "brand": detect_brand(model), "unit": unit,
                "qty": cnt, "qty_conf": "high",
                "source": "图块名", "raw_text": blk, "evidence": f"图块 {blk} ×{cnt}",
            })

    # 合并优先级：原理图图块 > PDF 材料表 > 文字扫描/块名
    if block_items:
        seen = {(i["cabinet"], i["model"].upper()) for i in block_items}
        items = list(block_items)
        for it in table_items + text_items + block_name_items:
            k = (it["cabinet"], it["model"].upper())
            if k not in seen:
                seen.add(k)
                items.append(it)
        warnings.append(
            f"已按原理图图块识别：候选图块 {bstats['blocks']} 个（搜索半径 {bstats['search_radius']}），"
            f"匹配 {bstats['matched']} 个，生成 {len(block_items)} 种物料；"
            f"其余 {len(items) - len(block_items)} 项来自表格/文字补充。"
        )
    elif table_items:
        seen = {(i["cabinet"], i["model"].upper()) for i in table_items}
        items = list(table_items)
        for it in text_items + block_name_items:
            k = (it["cabinet"], it["model"].upper())
            if k not in seen:
                seen.add(k)
                items.append(it)
        warnings.append(
            f"已按 PDF 结构化材料表提取 {len(table_items)} 种物料，其余 {len(items) - len(table_items)} 项来自文字扫描补充。"
        )
    else:
        items = text_items + block_name_items
        if text_items or block_name_items:
            warnings.append("未识别到原理图图块或结构化表格，已退回文字扫描模式，数量置信度偏低。")

    # 型号规范化
    for it in items:
        raw_ctx = it.get("raw_text") or it.get("evidence") or ""
        it["model"] = to_generic_model(it["model"])
        if it.get("name") == "塑壳断路器":
            it["model"] = mccb_rule_model(raw_ctx, it["model"])
        if it.get("name") == "中间继电器" and "底座" not in it["model"]:
            it["model"] = f"{it['model']}+底座"
        if it.get("name") == "浪涌保护器":
            it["model"] = spd_rule_model(it["model"])
        if it.get("name") == "塑壳断路器" and "电动机保护" in it["model"]:
            it["model"] = it["model"].rstrip("。") + "。含报警辅助点和开关辅助点。"
        if "接触器" in it.get("name", ""):
            it["model"] = (it["model"] + "。辅助触点3常开+2常闭；线圈电压、使用类别按图核实。").strip("。") + "。"
        std = STANDARD_MODELS.get(it.get("name", ""))
        if std:
            it["model"] = std["model"]
            it["note"] = std["note"]
            if it["name"] in ("变频器", "软启动器"):
                p = _power_prefix(raw_ctx)
                if p:
                    it["model"] = p + it["model"]

    items = merge_duplicates(items)

    for it in items:
        if it["model"].upper().startswith(("MCB", "MCCB", "ACB")) or "断路" in it["name"]:
            it["breaking_capacity"] = breaking_capacity(it["model"])

    seen_ids = {c["id"] for c in cabinets}
    for it in items:
        if it["cabinet"] not in seen_ids:
            seen_ids.add(it["cabinet"])
            cabinets.append({"id": it["cabinet"], "rows": []})

    if not items:
        warnings.append("未识别到任何元器件型号。请检查：图纸是否为扫描件、型号是否在图块属性里、或需人工录入。")
    low = [i for i in items if i["qty_conf"] == "low"]
    if low:
        warnings.append(f"{len(low)} 项数量置信度低，必须人工核对。")

    return {
        "voltage_class": voltage,
        "cabinet_size": {"w": size[0], "h": size[1], "d": size[2], "basis": size[3]} if size else None,
        "cabinets": [{"id": c["id"], "rows": len(c["rows"])} for c in cabinets],
        "items": items,
        "warnings": warnings,
        "text_lines": len(lines),
    }


def merge_duplicates(items):
    order = {"high": 3, "medium": 2, "low": 1}
    merged = {}
    for it in items:
        key = (it["cabinet"], it["model"].upper())
        if key in merged:
            m = merged[key]
            m["qty"] += it["qty"]
            if order[it["qty_conf"]] < order[m["qty_conf"]]:
                m["qty_conf"] = it["qty_conf"]
            if it.get("evidence") and it["evidence"] not in m.get("evidence", ""):
                m["evidence"] = (m.get("evidence", "") + " | " + it["evidence"])[:120]
        else:
            merged[key] = dict(it)
    return list(merged.values())


def derive_copper(items, size, cab_count, lines):
    return [], ["铜排未按图纸逐段确认：请按 copper_segments.py 输入真实或标记为估算的分段，不将缺失项视为零。"]


def detect_cabinet_type(lines):
    text = "\n".join(lines).upper()
    if "MNS" in text:
        if re.search(r"MNS[^\n]{0,12}固定", text):
            return "MNS固定式"
        return "MNS抽屉式"
    if re.search(r"XL-?21", text):
        return "XL-21"
    if "JXF" in text:
        return "JXF"
    if "GGD" in text:
        return "GGD"
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("extract", help="extract.json")
    ap.add_argument("--out", default="work/items.json")
    ap.add_argument("--cabinet-name", default="", help="强制单柜名（如 AP-01）")
    ap.add_argument("--cabinet-type", default="",
                    help="强制柜体型号：XL-21 / JXF / GGD / MNS抽屉式 / MNS固定式")
    a = ap.parse_args()

    ext = read_json(a.extract)
    res = extract_items(ext)
    lines = [r.get("text", "") for r in ext.get("rows", [])]

    size = res["cabinet_size"]
    size_t = (size["w"], size["h"], size["d"]) if size else None
    cab_count = max(1, len(res["cabinets"]))
    if a.cabinet_name:
        for c in res["cabinets"]:
            c["id"] = a.cabinet_name
        for it in res["items"]:
            it["cabinet"] = a.cabinet_name

    copper, cwarn = derive_copper(res["items"], size_t, cab_count, lines)
    res["copper"] = copper
    cab_type = a.cabinet_type or detect_cabinet_type(lines)
    res["cabinet_type"] = cab_type
    res["cabinet_parts"] = []
    res["warnings"].append("柜体及固定配套件须逐柜确认后录入，未自动均摊。")
    res["warnings"].extend(cwarn)

    write_json(a.out, res)

    print(f"柜型判定：{res['voltage_class']}")
    if size:
        print(f"柜体尺寸：{size['w']}×{size['h']}×{size['d']} mm（{size['basis']}）")
    else:
        print("柜体尺寸：未识别")
    print(f"柜数：{cab_count}  识别元器件：{len(res['items'])} 项")
    for it in res["items"][:15]:
        print(f"  [{it['cabinet']}] {it['name']:<12} {it['model']:<22} {it['qty']:>3}{it['unit']}  ({it['qty_conf']})")
    if len(res["items"]) > 15:
        print(f"  ... 共 {len(res['items'])} 项")
    if res["warnings"]:
        print("\n[!] 需注意：")
        for w in res["warnings"]:
            print(f"  - {w}")
    print(f"\n-> {a.out}")


if __name__ == "__main__":
    setup_stdout()
    main()
