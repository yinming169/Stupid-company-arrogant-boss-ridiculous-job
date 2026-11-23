"""统一入口：检查依赖、自动识别全格式输入并调用标准报价流水线。"""
import argparse
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys

from common import setup_stdout
from dispatch import scan
from extract import _find_dwg_converter

HERE = pathlib.Path(__file__).resolve().parent


def module(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def program(names, hints=()):
    for n in names:
        found = shutil.which(n)
        if found:
            return found
    return next((str(p) for p in map(pathlib.Path, hints) if p.is_file()), None)


def status():
    dwg_kind, dwg_exe = _find_dwg_converter()
    return {
        "python": sys.executable,
        "modules": {
            n: module(n)
            for n in ("ezdxf", "fitz", "pdfplumber", "pypdfium2", "openpyxl", "rapidocr_onnxruntime", "paddleocr")
        },
        "dwg_converter": {"kind": dwg_kind, "path": dwg_exe} if dwg_exe else None,
        "freecad": program(
            ("FreeCAD.exe", "freecad", "FreeCADCmd.exe"),
            [r"C:\Program Files\FreeCAD 1.1\bin\FreeCAD.exe", r"D:\Program Files\FreeCAD 1.1\bin\FreeCAD.exe"],
        ),
        "gelectrical": program(("GElectrical.exe", "gelectrical")),
        "ocr_ready": module("rapidocr_onnxruntime") or module("paddleocr"),
        "note": "支持 DWG(自动转DXF)、DXF、矢量PDF、扫描PDF(自动转图OCR)及图片；出表后强制通过单位格式门禁校验。",
    }


def main():
    setup_stdout()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--status", action="store_true", help="检查工具与依赖可用性")
    p.add_argument("--input", help="图纸文件或目录")
    p.add_argument("--db", help="价格库文件，出报价单时需要")
    p.add_argument("--out", help="报价表输出路径")
    p.add_argument("--work", default="work", help="中间文件目录")
    p.add_argument("--copper-segments", help="经核对的铜排分段 JSON（透传给 pipeline.py）")
    p.add_argument("--cabinet-name", default="", help="强制单柜名")
    a = p.parse_args()
    report = status()
    if a.status or not a.input:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    if not a.input:
        return 0
    if not os.path.exists(a.input):
        print("输入路径不存在", file=sys.stderr)
        return 2
    files = scan(a.input)
    if not files:
        print("没有找到支持的图纸", file=sys.stderr)
        return 2
    print("图纸分流：")
    for f in files:
        print(" -", f["name"], f["note"])
    if not a.db and not a.out:
        return 0
    if not a.db or not a.out:
        print("生成报价表须同时提供 --db 和 --out", file=sys.stderr)
        return 2
    if not os.path.isfile(a.db):
        print("价格库不存在", file=sys.stderr)
        return 2

    if any(f["kind"] == "dwg" for f in files) and not report["dwg_converter"]:
        print("检测到 DWG 文件但未找到 dwg2dxf / ODAFileConverter，请安装转换器或另存为 DXF。", file=sys.stderr)
        return 2
    if any(f["kind"] in ("dxf", "dwg") for f in files) and not report["modules"]["ezdxf"]:
        print("当前 Python 缺少依赖：ezdxf", file=sys.stderr)
        return 2
    if any(f["kind"] == "pdf" for f in files) and not (report["modules"]["fitz"] or report["modules"]["pdfplumber"]):
        print("当前 Python 缺少 PDF 解析依赖：fitz 或 pdfplumber", file=sys.stderr)
        return 2
    if any(f["kind"] == "image" for f in files) and not report["ocr_ready"]:
        print("当前 Python 缺少 OCR 依赖：rapidocr_onnxruntime 或 paddleocr", file=sys.stderr)
        return 2

    cmd = [
        sys.executable, str(HERE / "pipeline.py"),
        "--input", os.path.abspath(a.input),
        "--db", os.path.abspath(a.db),
        "--out", os.path.abspath(a.out),
        "--work", os.path.abspath(a.work),
    ]
    if a.copper_segments:
        cmd += ["--copper-segments", os.path.abspath(a.copper_segments)]
    if a.cabinet_name:
        cmd += ["--cabinet-name", a.cabinet_name]
    return subprocess.run(cmd).returncode


if __name__ == "__main__":
    sys.exit(main())
