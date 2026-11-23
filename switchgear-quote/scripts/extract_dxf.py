"""DXF 图纸提取：图块引用 + 嵌套块展开 + ATTRIB 属性 + 文字 + 标注坐标修复。

修复重点：
1. 递归展开嵌套 INSERT（整柜块/回路组合块内的子图块与块内文字不再漏检）；
2. 将图块 ATTRIB 属性同步写入 texts（带真实世界坐标），供下游型号与柜号匹配；
3. 按 Layout（Model / 图纸空间）独立聚行，并依据中位字高自适应容差，解决 1:1 与 1:100 图纸聚行失效问题；
4. 修复 DIMENSION 坐标写死 (0, 0) 的缺陷。
"""
import os

from common import group_text_rows, write_json


def _iter_layouts(doc):
    """模型空间 + 所有图纸空间（标题栏常在图纸空间）。"""
    yield "Model", doc.modelspace()
    for name in doc.layouts.names():
        if name.lower() == "model":
            continue
        try:
            yield name, doc.layouts.get(name)
        except Exception:
            continue


def _safe_xy(pt):
    try:
        return round(float(pt[0]), 2), round(float(pt[1]), 2)
    except Exception:
        return 0.0, 0.0


def _collect_entity(e, layout_name, inserts, texts, tables, block_count, depth=0, max_depth=3, parent_layer=None):
    t = e.dxftype()
    layer = getattr(e.dxf, "layer", None) or parent_layer or "0"
    if layer == "0" and parent_layer:
        layer = parent_layer

    if t == "INSERT":
        name = getattr(e.dxf, "name", "") or ""
        block_count[name] = block_count.get(name, 0) + 1
        attribs = {}
        x, y = _safe_xy(getattr(e.dxf, "insert", (0, 0)))
        try:
            for att in e.attribs:
                tag = (att.dxf.tag or "").strip()
                val = (att.dxf.text or "").strip()
                if tag or val:
                    attribs[tag] = val
                if val:
                    ax, ay = _safe_xy(getattr(att.dxf, "insert", (x, y)))
                    texts.append({
                        "layout": layout_name,
                        "text": val,
                        "layer": getattr(att.dxf, "layer", layer) or layer,
                        "x": ax,
                        "y": ay,
                        "h": round(float(getattr(att.dxf, "height", 0) or 0), 2),
                        "from_attrib": tag or name,
                    })
        except Exception:
            pass

        inserts.append({
            "layout": layout_name,
            "block": name,
            "layer": layer,
            "attribs": attribs,
            "x": x,
            "y": y,
            "depth": depth,
        })

        # 递归展开嵌套图块内的子实体（TEXT / MTEXT / 子 INSERT）
        if depth < max_depth and hasattr(e, "virtual_entities"):
            try:
                for sub in e.virtual_entities():
                    st = sub.dxftype()
                    if st in ("TEXT", "MTEXT", "INSERT"):
                        _collect_entity(
                            sub, layout_name, inserts, texts, tables,
                            block_count, depth=depth + 1, max_depth=max_depth,
                            parent_layer=layer,
                        )
            except Exception:
                pass

    elif t == "TEXT":
        v = (getattr(e.dxf, "text", "") or "").strip()
        if v:
            x, y = _safe_xy(getattr(e.dxf, "insert", (0, 0)))
            texts.append({
                "layout": layout_name,
                "text": v,
                "layer": layer,
                "x": x,
                "y": y,
                "h": round(float(getattr(e.dxf, "height", 0) or 0), 2),
            })

    elif t == "MTEXT":
        v = e.plain_text().strip() if hasattr(e, "plain_text") else ""
        if v:
            x, y = _safe_xy(getattr(e.dxf, "insert", (0, 0)))
            texts.append({
                "layout": layout_name,
                "text": v,
                "layer": layer,
                "x": x,
                "y": y,
                "h": round(float(getattr(e.dxf, "char_height", 0) or 0), 2),
            })

    elif t in ("LINE", "LWPOLYLINE", "POLYLINE"):
        tables.append({"layout": layout_name, "type": t})

    elif t == "DIMENSION":
        try:
            v = e.get_measurement()
            if isinstance(v, (int, float)):
                pt = getattr(e.dxf, "text_midpoint", None) or getattr(e.dxf, "defpoint", (0, 0))
                x, y = _safe_xy(pt)
                texts.append({
                    "layout": layout_name,
                    "text": f"{v:.1f}",
                    "layer": layer,
                    "x": x,
                    "y": y,
                    "h": 0.0,
                    "from_dim": True,
                })
        except Exception:
            pass


def extract_dxf(path):
    import ezdxf
    doc = ezdxf.readfile(path)
    inserts, texts, tables = [], [], []
    block_count = {}

    for layout_name, layout in _iter_layouts(doc):
        for e in layout:
            _collect_entity(e, layout_name, inserts, texts, tables, block_count, depth=0)

    # 按 Layout 独立聚行，并基于中位字高自适应容差
    rows = []
    layouts_seen = []
    for t in texts:
        if t["layout"] not in layouts_seen:
            layouts_seen.append(t["layout"])
    for lname in layouts_seen:
        ltexts = [t for t in texts if t["layout"] == lname and not t.get("from_dim")]
        rows.extend(group_text_rows(ltexts, tol=None, y_desc=True))

    return {
        "file": os.path.abspath(path),
        "source_type": "dxf",
        "inserts": inserts,
        "texts": texts,
        "rows": rows,
        "tables": [],
        "block_count": block_count,
        "line_count": len(tables),
        "dxf_version": doc.dxfversion,
    }


def _group_rows(texts, tol=None):
    """兼容旧调用签名：把文字按坐标聚成行。"""
    return group_text_rows(texts, tol=tol, y_desc=True)


if __name__ == "__main__":
    import sys
    from common import setup_stdout
    setup_stdout()
    res = extract_dxf(sys.argv[1])
    out = sys.argv[2] if len(sys.argv) > 2 else None
    if out:
        write_json(out, res)
        print(f"写入 {out}")
    print(f"图块 {len(res['inserts'])} 个 / 文字 {len(res['texts'])} 条 / 行 {len(res['rows'])} 行")
