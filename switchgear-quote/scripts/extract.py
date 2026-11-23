"""按 manifest 逐个提取，合并成统一的 extract.json。

修复重点：
1. 自动调用 LibreDWG (dwg2dxf) 或 ODAFileConverter 将 DWG 转为临时 DXF 并校验实体数；
2. 对 PDF 中检出的 scanned_pages（纯扫描 PDF、混合型 PDF 或 SHX 曲线字页）自动按 300 DPI 渲染并送 extract_ocr；
3. 保留各文件提取警告与来源标记，供下游 classify.py 与人工复核使用。
"""
import argparse
import os
import pathlib
import shutil
import subprocess
import tempfile

from common import read_json, setup_stdout, write_json


def _find_dwg_converter():
    """查找本机 DWG->DXF 转换器（优先 dwg2dxf，其次 ODAFileConverter）。"""
    for exe in ("dwg2dxf", "dwg2dxf.exe"):
        found = shutil.which(exe)
        if found:
            return "libredwg", found
    # 检查工作区常见路径
    here = pathlib.Path(__file__).resolve()
    for p in list(here.parents):
        cand = p / ".workbuddy-ai" / "tools" / "libredwg" / "dwg2dxf.exe"
        if cand.is_file():
            return "libredwg", str(cand)
        cand_unix = p / ".workbuddy-ai" / "tools" / "libredwg" / "dwg2dxf"
        if cand_unix.is_file():
            return "libredwg", str(cand_unix)
    for exe in ("ODAFileConverter", "ODAFileConverter.exe"):
        found = shutil.which(exe)
        if found:
            return "oda", found
    return None, None


def convert_dwg_to_dxf(dwg_path, out_dir):
    """将单个 DWG 转为 DXF，返回 (dxf_path, warnings)。"""
    kind, exe = _find_dwg_converter()
    if not exe:
        raise RuntimeError(
            "未找到 DWG 转换器（dwg2dxf / ODAFileConverter）。请安装 LibreDWG 或用 CAD 另存为 DXF。"
        )
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(dwg_path))[0]
    dxf_path = os.path.join(out_dir, stem + ".dxf")
    warnings = []

    if kind == "libredwg":
        proc = subprocess.run(
            [exe, "-y", "-o", dxf_path, dwg_path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        stderr = (proc.stderr or "") + (proc.stdout or "")
        if "Proxy" in stderr or "PROXY" in stderr or "AcDbZombieEntity" in stderr:
            warnings.append("DWG 含自定义/天正代理实体，LibreDWG 转换可能丢失部分图元，建议用 CAD/ODA 复核。")
        if not os.path.isfile(dxf_path) or os.path.getsize(dxf_path) == 0:
            raise RuntimeError(f"dwg2dxf 转换失败（退出码 {proc.returncode}）：{stderr[:240]}")
    else:
        with tempfile.TemporaryDirectory() as src_tmp:
            shutil.copy2(dwg_path, os.path.join(src_tmp, os.path.basename(dwg_path)))
            proc = subprocess.run(
                [exe, src_tmp, out_dir, "ACAD2018", "DXF", "0", "1", "*.dwg"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if not os.path.isfile(dxf_path) or os.path.getsize(dxf_path) == 0:
                raise RuntimeError(f"ODAFileConverter 转换失败（退出码 {proc.returncode}）")

    return dxf_path, warnings


def _render_pdf_page_to_png(pdf_path, page_num, out_png, dpi=300):
    """将 PDF 指定页（1-indexed）渲染为高分辨率 PNG，供 OCR 使用。"""
    try:
        import pypdfium2
        pdf = pypdfium2.PdfDocument(pdf_path)
        scale = dpi / 72.0
        img = pdf[page_num - 1].render(scale=scale).to_pil().convert("RGB")
        img.save(out_png)
        return out_png
    except ImportError:
        import fitz
        doc = fitz.open(pdf_path)
        page = doc[page_num - 1]
        pix = page.get_pixmap(dpi=dpi)
        pix.save(out_png)
        doc.close()
        return out_png


def _run_ocr_on_scanned_pages(pdf_path, pdf_res, work_dir):
    """对 PDF 中的扫描页/SHX 曲线字页逐页渲染并 OCR，结果合并回 pdf_res。"""
    scanned = pdf_res.get("scanned_pages") or []
    if not scanned:
        return pdf_res
    try:
        from extract_ocr import extract_image
    except ImportError as e:
        pdf_res.setdefault("warnings", []).append(
            f"检测到 {len(scanned)} 页扫描/曲线字页（{scanned}），但未安装 OCR 引擎（rapidocr_onnxruntime / paddleocr）：{e}"
        )
        return pdf_res

    ocr_dir = os.path.join(work_dir, "_pdf_ocr_pages")
    os.makedirs(ocr_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(pdf_path))[0]
    ocr_rows, low_conf_total = [], 0

    for pno in scanned:
        png_path = os.path.join(ocr_dir, f"{stem}_p{pno:03d}.png")
        try:
            _render_pdf_page_to_png(pdf_path, pno, png_path, dpi=300)
            ores = extract_image(png_path, page_num=pno)
            for r in ores.get("rows", []):
                r["page"] = pno
                r["from_ocr"] = True
                ocr_rows.append(r)
            low_conf_total += int(ores.get("low_confidence", 0))
            if ores.get("warning"):
                pdf_res.setdefault("warnings", []).append(f"第{pno}页 OCR：{ores['warning']}")
        except Exception as ex:
            pdf_res.setdefault("warnings", []).append(f"第{pno}页转图 OCR 失败：{ex}")

    if ocr_rows:
        pdf_res["rows"] = list(pdf_res.get("rows", [])) + ocr_rows
        pdf_res["ocr_pages"] = scanned
        pdf_res["ocr_row_count"] = len(ocr_rows)
        if pdf_res.get("source_type") == "pdf_scanned":
            pdf_res["source_type"] = "pdf_scanned_ocr"
        else:
            pdf_res["source_type"] = "pdf_hybrid_ocr"
    if low_conf_total:
        pdf_res.setdefault("warnings", []).append(
            f"PDF 扫描页共 {low_conf_total} 条 OCR 低置信度结果（<0.8），必须对照原图人工复核。"
        )
    return pdf_res


def run_one(entry, work_dir="work"):
    kind = entry["kind"]
    path = entry["path"]
    if kind == "dwg" or kind == "dwg_need_convert":
        dxf_dir = os.path.join(work_dir, "_dwg_converted")
        dxf_path, conv_warns = convert_dwg_to_dxf(path, dxf_dir)
        from extract_dxf import extract_dxf
        res = extract_dxf(dxf_path)
        res["original_dwg"] = os.path.abspath(path)
        res["source_type"] = "dwg_via_dxf"
        if conv_warns:
            res.setdefault("warnings", []).extend(conv_warns)
        if not res.get("inserts") and not res.get("texts"):
            res.setdefault("warnings", []).append("DWG 转 DXF 后实体数为 0，可能为加密/天正代理图纸，请用 CAD 另存为标准 DXF。")
        return res
    if kind == "dxf":
        from extract_dxf import extract_dxf
        return extract_dxf(path)
    if kind == "pdf":
        from extract_pdf import extract_pdf
        res = extract_pdf(path)
        return _run_ocr_on_scanned_pages(path, res, work_dir)
    if kind == "image":
        try:
            from extract_ocr import extract_image
            return extract_image(path)
        except ImportError:
            return {
                "file": path, "source_type": "image_no_ocr", "rows": [],
                "inserts": [], "tables": [],
                "error": "未安装 OCR 依赖（rapidocr_onnxruntime 或 paddleocr），请安装后重试或改用矢量 PDF/DXF",
            }
    return {
        "file": path, "source_type": "skipped", "rows": [],
        "inserts": [], "tables": [], "error": entry.get("note", "不支持的格式"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("--out", default="work/extract.json")
    a = ap.parse_args()

    man = read_json(a.manifest)
    work_dir = os.path.dirname(os.path.abspath(a.out)) or "work"
    files, merged_rows, merged_tables = [], [], []

    for e in man["files"]:
        print(f"提取 {e['name']} ...", end="", flush=True)
        try:
            res = run_one(e, work_dir=work_dir)
        except Exception as ex:
            res = {
                "file": e["path"], "source_type": "error", "rows": [],
                "inserts": [], "tables": [], "error": f"{type(ex).__name__}: {ex}",
            }
        res["kind"] = e["kind"]
        res["name"] = e["name"]
        files.append(res)
        for r in res.get("rows", []):
            r["file"] = e["name"]
            merged_rows.append(r)
        for tb in res.get("tables", []):
            tb_copy = dict(tb)
            tb_copy["file"] = e["name"]
            merged_tables.append(tb_copy)
        n = len(res.get("rows", []))
        nt = len(res.get("tables", []))
        flag = f" [!] {res['error']}" if res.get("error") else ""
        print(f" {n} 行 / {nt} 表{flag}")

    out = {"manifest": man["input"], "files": files, "rows": merged_rows, "tables": merged_tables}
    write_json(a.out, out)

    ok = sum(1 for f in files if not f.get("error"))
    print(f"\n完成 {ok}/{len(files)} 个文件，共 {len(merged_rows)} 行 / {len(merged_tables)} 张表 -> {a.out}")
    for f in files:
        if f.get("error"):
            print(f"  ! {f['name']}: {f['error']}")
        for w in f.get("warnings", []):
            print(f"  [注] {f['name']}: {w}")


if __name__ == "__main__":
    setup_stdout()
    main()
