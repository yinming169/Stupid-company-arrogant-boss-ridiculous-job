"""PDF 图纸提取：文字层 + Y容差聚行 + 单次打开抽表 + 扫描件/SHX曲线字判定。

修复重点：
1. pdfplumber 整个文件只打开一次（避免每页重复 open 导致大文件极慢）；
2. 文字层按每页 Y 坐标容差聚行，使同行分散的型号、参数、数量保持在同一行；
3. 兼容 PyMuPDF (fitz) 与 pypdf/pdfplumber 双路径，同时检测 SHX 矢量曲线字与纯扫描页并写入 scanned_pages 供 extract.py 自动转图 OCR。
"""
import os

from common import group_text_rows


def _extract_page_spans_fitz(page, page_num):
    d = page.get_text("dict")
    spans_out, char_count = [], 0
    for block in d.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            txt = "".join(s.get("text", "") for s in spans).strip()
            if not txt:
                continue
            char_count += len(txt)
            bbox = line.get("bbox", (0, 0, 0, 0))
            size = max((s.get("size", 0) for s in spans), default=0)
            spans_out.append({
                "page": page_num,
                "text": txt,
                "x": round(float(bbox[0]), 1),
                "y": round(float(bbox[1]), 1),
                "size": round(float(size), 1),
            })
    has_drawings = len(page.get_drawings() or []) > 50
    return spans_out, char_count, has_drawings


def _extract_page_words_plumber(pl_page, page_num):
    words = pl_page.extract_words(keep_blank_chars=False, use_text_flow=False) or []
    spans_out, char_count = [], 0
    for w in words:
        txt = (w.get("text") or "").strip()
        if not txt:
            continue
        char_count += len(txt)
        h = float(w.get("bottom", 0)) - float(w.get("top", 0))
        spans_out.append({
            "page": page_num,
            "text": txt,
            "x": round(float(w.get("x0", 0)), 1),
            "y": round(float(w.get("top", 0)), 1),
            "size": round(max(h, 6.0), 1),
        })
    has_drawings = len(getattr(pl_page, "lines", []) or []) + len(getattr(pl_page, "curves", []) or []) > 50
    return spans_out, char_count, has_drawings


def extract_pdf(path, max_pages=None, want_tables=True):
    pages, all_rows, all_tables, scanned_pages = [], [], [], []
    warnings = []

    use_fitz = False
    doc = None
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(path)
        use_fitz = True
    except ImportError:
        doc = None

    pl_doc = None
    try:
        import pdfplumber
        pl_doc = pdfplumber.open(path)
    except Exception as e:
        if not use_fitz:
            raise RuntimeError(f"缺少 PDF 解析库（PyMuPDF 或 pdfplumber）：{e}") from e
        warnings.append(f"pdfplumber 不可用，跳过表格抽取：{e}")

    try:
        total_pages = len(doc) if use_fitz else len(pl_doc.pages)
        limit = min(total_pages, max_pages) if max_pages else total_pages

        for i in range(limit):
            page_num = i + 1
            if use_fitz:
                spans, char_count, has_drawings = _extract_page_spans_fitz(doc[i], page_num)
            else:
                spans, char_count, has_drawings = _extract_page_words_plumber(pl_doc.pages[i], page_num)

            # 同页按 Y 容差聚行，避免同行型号与数量被拆成两行
            rows = group_text_rows(spans, tol=None, y_desc=False)

            is_scanned = char_count < 20
            scan_reason = ""
            if is_scanned:
                scanned_pages.append(page_num)
                scan_reason = "疑似SHX矢量曲线字（无文字层）" if has_drawings else "扫描图片页（无文字层）"

            page_info = {
                "page": page_num,
                "is_scanned": is_scanned,
                "scan_reason": scan_reason,
                "char_count": char_count,
                "row_count": len(rows),
            }
            pages.append(page_info)
            all_rows.extend(rows)

            if want_tables and not is_scanned and pl_doc is not None and i < len(pl_doc.pages):
                try:
                    for tb in pl_doc.pages[i].extract_tables() or []:
                        if tb and len(tb) > 1:
                            cleaned = [
                                [(c or "").replace("\n", " ").strip() for c in r]
                                for r in tb
                                if any((c or "").strip() for c in r)
                            ]
                            if len(cleaned) > 1:
                                all_tables.append({
                                    "page": page_num,
                                    "rows": cleaned,
                                })
                except Exception as e:
                    page_info["table_error"] = str(e)
    finally:
        if doc is not None:
            doc.close()
        if pl_doc is not None:
            pl_doc.close()

    return {
        "file": os.path.abspath(path),
        "source_type": "pdf_scanned" if len(scanned_pages) == len(pages) and pages else "pdf_vector",
        "pages": pages,
        "rows": all_rows,
        "tables": all_tables,
        "scanned_pages": scanned_pages,
        "inserts": [],
        "texts": [],
        "warnings": warnings,
    }


if __name__ == "__main__":
    import sys
    from common import setup_stdout, write_json
    setup_stdout()
    res = extract_pdf(sys.argv[1])
    out = sys.argv[2] if len(sys.argv) > 2 else None
    if out:
        write_json(out, res)
        print(f"写入 {out}")
    print(f"类型 {res['source_type']} / 页 {len(res['pages'])} / 行 {len(res['rows'])} / 表 {len(res['tables'])}")
    if res["scanned_pages"]:
        print(f"扫描/曲线字页: {res['scanned_pages']} —— 需 OCR 或人工复核")
