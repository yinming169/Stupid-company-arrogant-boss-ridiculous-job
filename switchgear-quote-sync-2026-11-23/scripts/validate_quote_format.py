"""单位标准格式防篡改校验器（硬门禁）。

唯一锁定标准：assets/九华新材_柜箱报价参考.xlsx 规定的六列单表分柜格式：
  1. 仅允许 1 张工作表，表名必须为「分项报价表」；
  2. 严格 A–F 六列，严禁出现第 7 列（G 列）数据；
  3. 每个柜/箱区块首行必须满足：A:C 合并、D="台"、F="以下为单台配置"；
  4. 区块内序号从 1 起连续递增（含末段五项汇总行）；
  5. 每个区块末尾五项严格为：材料小计 / 制造费用 / 利润 / 税费 / 产品报价；
  6. 相邻柜/箱区块之间必须保留至少一整空行；
  7. 断路器（MCB/MCCB/ACB）型号规格必须包含 Icu 极限分断标识。
"""
import argparse
import re
import sys

from openpyxl import load_workbook

SUMMARY_LABELS = ("材料小计", "制造费用", "利润", "税费", "产品报价")


def validate_quote_xlsx(path):
    """校验报价单是否严格符合单位唯一标准格式，返回错误列表（空列表表示通过）。"""
    errors = []
    wb = load_workbook(path, data_only=False)

    if wb.sheetnames != ["分项报价表"]:
        errors.append(f"工作表不符合唯一标准：期望 ['分项报价表']，实际 {wb.sheetnames}")
        return errors

    ws = wb["分项报价表"]

    # 1. 严禁第 7 列及以上有非空内容
    if ws.max_column > 6:
        for r in range(1, ws.max_row + 1):
            for c in range(7, ws.max_column + 1):
                if ws.cell(r, c).value not in (None, ""):
                    errors.append(f"禁止超过 6 列（A–F）：单元格 R{r}C{c} 存在非法内容 {ws.cell(r, c).value!r}")
                    break

    merged_ac = {
        (rng.min_row, rng.min_col, rng.max_row, rng.max_col)
        for rng in ws.merged_cells.ranges
    }

    def is_blank_row(r):
        return all(ws.cell(r, c).value in (None, "") for c in range(1, 7))

    # 2. 按区块解析并逐项核验
    r = 1
    blocks = 0
    max_r = ws.max_row
    while r <= max_r:
        if is_blank_row(r):
            r += 1
            continue

        blocks += 1
        # 检查区块首行
        if (r, 1, r, 3) not in merged_ac:
            errors.append(f"第 {blocks} 个区块首行 R{r} 未合并 A{r}:C{r}")
        if not str(ws.cell(r, 1).value or "").strip():
            errors.append(f"第 {blocks} 个区块首行 R{r} 缺少柜/箱名称")
        if str(ws.cell(r, 4).value or "").strip() != "台":
            errors.append(f"第 {blocks} 个区块首行 R{r} D 列应为 '台'，实际 {ws.cell(r, 4).value!r}")
        if str(ws.cell(r, 6).value or "").strip() != "以下为单台配置":
            errors.append(f"第 {blocks} 个区块首行 R{r} F 列应为 '以下为单台配置'，实际 {ws.cell(r, 6).value!r}")

        r += 1
        seq = 1
        labels_seen = []
        while r <= max_r and not is_blank_row(r):
            # 若误把下一个区块紧贴（无空行）
            if (r, 1, r, 3) in merged_ac and str(ws.cell(r, 6).value or "").strip() == "以下为单台配置":
                errors.append(f"第 {blocks} 个区块与下一个区块（R{r}）之间缺少必需的空白分隔行")
                break

            idx_val = ws.cell(r, 1).value
            name_val = str(ws.cell(r, 2).value or "").strip()
            model_val = str(ws.cell(r, 3).value or "").strip()

            if idx_val != seq:
                errors.append(f"R{r} 序号不连续：期望 {seq}，实际 {idx_val!r}")
            seq += 1
            labels_seen.append(name_val)

            # 断路器 Icu 规范检查（跳过汇总行）
            if name_val not in SUMMARY_LABELS and model_val:
                if re.match(r"^(MCB|MCCB|ACB)\b", model_val, re.I) and "ICU" not in model_val.upper():
                    errors.append(f"R{r} 断路器型号缺少 Icu 极限分断标注：{model_val!r}")
            r += 1

        if len(labels_seen) < 5 or tuple(labels_seen[-5:]) != SUMMARY_LABELS:
            errors.append(
                f"第 {blocks} 个区块末尾五项汇总行不匹配：期望 {SUMMARY_LABELS}，实际 {tuple(labels_seen[-5:])}"
            )

    if blocks == 0:
        errors.append("工作表为空，未检测到任何柜/箱配置区块")

    return errors


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("xlsx", help="待校验的报价单 xlsx 路径")
    a = ap.parse_args()
    errs = validate_quote_xlsx(a.xlsx)
    if errs:
        print(f"[格式门禁失败] {a.xlsx} 发现 {len(errs)} 处违规：", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)
    print(f"[格式门禁通过] {a.xlsx} 严格符合单位六列单表分柜标准。")


if __name__ == "__main__":
    main()
