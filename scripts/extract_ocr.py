"""图片/扫描件 OCR 提取（统一引擎 + 90°/270° 旋正 + 大图分块切图 + 同行聚合）。

修复重点：
1. 统一支持 rapidocr_onnxruntime（轻量优先，与书库 OCR 一致）与 paddleocr 双引擎；
2. 增加 0°/90°/180°/270° 整图方向检测与自动旋正（解决横排电气图竖存导致 OCR 全乱码）；
3. 对高分辨率 A1/A2 大图自动重叠切块（Tiling）并去重合并，防止细小元器件型号被缩放糊掉；
4. 按 Y 容差将同水平线 OCR 文本框聚合成行，使型号与数量保持在同一行。
"""
import os

from common import group_text_rows

_OCR_CACHE = None


def _load_ocr():
    global _OCR_CACHE
    if _OCR_CACHE is not None:
        return _OCR_CACHE
    try:
        from rapidocr_onnxruntime import RapidOCR
        _OCR_CACHE = ("rapidocr", RapidOCR())
        return _OCR_CACHE
    except ImportError:
        pass
    try:
        from paddleocr import PaddleOCR
        _OCR_CACHE = ("paddleocr", PaddleOCR(use_angle_cls=True, lang="ch", show_log=False))
        return _OCR_CACHE
    except ImportError as e:
        raise ImportError(
            "未安装 OCR 依赖。建议安装轻量版：pip install rapidocr-onnxruntime\n"
            "或安装：pip install paddlepaddle paddleocr"
        ) from e


def _run_ocr_array(engine_tuple, img_np):
    kind, engine = engine_tuple
    boxes_out = []
    if kind == "rapidocr":
        rows, _ = engine(img_np)
        for item in rows or []:
            box, text, conf = item[0], item[1], float(item[2])
            boxes_out.append((box, str(text).strip(), conf))
    else:
        result = engine.ocr(img_np, cls=True)
        for page in result or []:
            for item in page or []:
                box, (text, conf) = item[0], item[1]
                boxes_out.append((box, str(text).strip(), float(conf)))
    return boxes_out


def _auto_orient(img, engine_tuple):
    """检测 0°/90°/180°/270° 最佳阅读方向，按中位置信度×有效字数择优。"""
    import numpy as np
    from PIL import Image

    # 缩放至长边 <= 1400 做快速方向探测
    w, h = img.size
    scale = min(1.0, 1400.0 / max(w, h))
    probe = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR) if scale < 1.0 else img

    # 优先测 0°；若 0° 已清晰识别较多高置信度水平文字则直接放行，避免 4 倍耗时
    best_angle, best_score = 0, -1.0
    for angle in (0, 90, 270, 180):
        cand = probe.rotate(-angle, expand=True) if angle else probe
        res = _run_ocr_array(engine_tuple, np.asarray(cand))
        good = [r for r in res if r[2] >= 0.7 and len(r[1]) >= 2]
        score = sum(r[2] * min(len(r[1]), 12) for r in good)
        if score > best_score:
            best_score, best_angle = score, angle
        if angle == 0 and len(good) >= 15 and (sum(r[2] for r in good) / len(good)) >= 0.85:
            break

    if best_angle:
        return img.rotate(-best_angle, expand=True), best_angle
    return img, 0


def _tile_coords(length, tile_size=1800, overlap=200):
    if length <= tile_size:
        return [(0, length)]
    step = tile_size - overlap
    coords = []
    pos = 0
    while pos < length:
        end = min(length, pos + tile_size)
        coords.append((pos, end))
        if end >= length:
            break
        pos += step
    return coords


def _dedup_boxes(items, dist_tol=18.0):
    """去除切块重叠区产生的重复 OCR 框，保留置信度更高者。"""
    items = sorted(items, key=lambda r: -r["conf"])
    kept = []
    for it in items:
        dup = False
        for k in kept:
            if it["text"] == k["text"] and abs(it["x"] - k["x"]) <= dist_tol and abs(it["y"] - k["y"]) <= dist_tol:
                dup = True
                break
        if not dup:
            kept.append(it)
    return kept


def extract_image(path, page_num=1, tile_size=1800, overlap=200):
    import numpy as np
    from PIL import Image

    engine_tuple = _load_ocr()
    img = Image.open(path).convert("RGB")
    img, rotated_deg = _auto_orient(img, engine_tuple)
    w, h = img.size

    xs = _tile_coords(w, tile_size=tile_size, overlap=overlap)
    ys = _tile_coords(h, tile_size=tile_size, overlap=overlap)

    raw_items = []
    for y0, y1 in ys:
        for x0, x1 in xs:
            crop = img.crop((x0, y0, x1, y1))
            for box, text, conf in _run_ocr_array(engine_tuple, np.asarray(crop)):
                if not text:
                    continue
                bxs = [p[0] + x0 for p in box]
                bys = [p[1] + y0 for p in box]
                bh = max(bys) - min(bys)
                raw_items.append({
                    "text": text,
                    "x": round(float(min(bxs)), 1),
                    "y": round(float(min(bys)), 1),
                    "h": round(float(max(bh, 8.0)), 1),
                    "conf": round(float(conf), 3),
                    "page": page_num,
                })

    raw_items = _dedup_boxes(raw_items)
    rows = group_text_rows(raw_items, tol=None, y_desc=False)
    low = [r for r in raw_items if r["conf"] < 0.8]
    notes = []
    if rotated_deg:
        notes.append(f"已自动顺时针旋正 {rotated_deg}°")
    if len(xs) * len(ys) > 1:
        notes.append(f"大图已按 {len(xs)}×{len(ys)} 分块识别")
    if low:
        notes.append(f"{len(low)} 条 OCR 置信度 <0.8，必须人工复核")

    return {
        "file": os.path.abspath(path),
        "source_type": "image_ocr",
        "engine": engine_tuple[0],
        "rotated_deg": rotated_deg,
        "tiles": len(xs) * len(ys),
        "rows": rows,
        "raw_boxes": len(raw_items),
        "inserts": [],
        "tables": [],
        "low_confidence": len(low),
        "warning": "；".join(notes),
    }
