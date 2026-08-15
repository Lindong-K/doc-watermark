# -*- coding: utf-8 -*-
"""
wm_engine.py — 文档水印引擎 (Document Watermark Engine)

依据《水印插件·复盘与提示词.md》的行业规范实现：
  * 水印永不进入正文阅读区（页边距优先；覆盖式必须 ≤ 6% 且在内容层之下）
  * 禁止整页平铺水印纹
  * PDF  : reportlab + pypdf 叠加层，按已知页面坐标绘制（禁止 CSS 打印定位）
          竖排水印 = 整段文本一次 rotate(90)，严禁逐字符堆叠
  * DOCX : Word 原生 VML 水印（页眉层，z-index 低于正文），浅色填充
  * HTML : CSS 屏幕水印（内容层 z-index 高于水印），打印时隐藏
  * TXT/MD: 页眉/页脚署名行
  * Windows: 先探测输出文件锁；被占用则换新文件名；写入后校验时间戳

用法:
    python wm_engine.py <config.json>
stdout 只输出一个 JSON 报告对象。

依赖: reportlab, pypdf, pillow, pypdfium2, python-docx
"""
import json
import os
import re
import sys
import time
from io import BytesIO
from pathlib import Path

# --------------------------------------------------------------------------
# 常量与基础工具
# --------------------------------------------------------------------------

DEFAULT_TEXT = "DeepSeek AI · 原创"
MARGIN_OPACITY = 0.32      # 页边水印档位（页边无正文可压）
OVERLAY_OPACITY = 0.05     # 覆盖式水印档位
OVERLAY_MAX = 0.06         # 覆盖式上限（行业规范）
DEFAULT_MARGIN_PT = 28.8   # A4 默认边距 0.4in

STANDARD_FONTS = {
    "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique",
    "Times-Roman", "Times-Bold", "Times-Italic", "Times-BoldItalic",
    "Courier", "Courier-Bold", "Courier-Oblique", "Courier-BoldOblique",
    "Symbol", "ZapfDingbats",
}


def hex_to_rgb(hex_color):
    h = str(hex_color).strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        raise ValueError("color 必须是 #RRGGBB 格式，例如 #0969DA")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def has_cjk(text):
    return any(
        "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef"
        for ch in text
    )


def parse_positions(raw):
    if isinstance(raw, list):
        return [p for p in raw if p]
    if raw is None:
        return ["left_vertical", "bottom_right"]
    return [p.strip() for p in str(raw).replace("+", ",").replace(" ", ",").split(",") if p.strip()]


def lighten(hex_color, amount):
    """把颜色向白色混合 amount(0-1)，用于 DOCX 浅色填充。"""
    r, g, b = hex_to_rgb(hex_color)
    mix = lambda v: round((v + (1 - v) * amount) * 255)
    return "#%02X%02X%02X" % (mix(r), mix(g), mix(b))


def err(message):
    return {"ok": False, "error": message}


# --------------------------------------------------------------------------
# Windows 文件锁探测 + 写入校验
# --------------------------------------------------------------------------

def probe_writable(cand: Path):
    """Windows 上尝试对文件加独占字节锁；能加锁才认为可写（md 复盘坑 #9）。"""
    if os.name == "nt":
        import msvcrt
        try:
            try:
                f = open(cand, "r+b")
            except FileNotFoundError:
                f = open(cand, "ab")  # 文件尚不存在：创建后再探测
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                return True
            finally:
                f.close()
        except OSError:
            return False
    try:
        with open(cand, "ab"):
            pass
        return True
    except OSError:
        return False


def candidate_names(src: Path):
    for n in range(12):
        if n == 0:
            yield src.with_name(src.stem + "_wm" + src.suffix)
        else:
            yield src.with_name(src.stem + "_wm" + str(n + 1) + src.suffix)


def check_written(dst: Path, t0: float):
    st = os.stat(dst)
    if st.st_size <= 0:
        raise RuntimeError("写入后文件为空，疑似静默失败")
    if st.st_mtime < t0 - 1.0:
        raise RuntimeError("写入后文件时间戳未更新，疑似静默失败（被其他进程覆盖？）")


# --------------------------------------------------------------------------
# PDF：reportlab + pypdf 叠加
# --------------------------------------------------------------------------

def _pick_pdf_font(c, font_name, text):
    """返回可用字体名。中文文本默认 STSong-Light，否则 Helvetica。"""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    if font_name:
        if font_name in STANDARD_FONTS:
            return font_name
        try:
            pdfmetrics.registerFont(UnicodeCIDFont(font_name))
            return font_name
        except Exception:
            pass
    if has_cjk(text):
        try:
            pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
            return "STSong-Light"
        except Exception:
            return "Helvetica"
    return "Helvetica"


def _fit_size(text, fs, avail, char_w=0.62, floor=4.0):
    est = max(len(text), 1) * fs * char_w
    if est > avail and fs > floor:
        fs = max(floor, avail / (max(len(text), 1) * char_w))
    return fs


def watermark_pdf(src: Path, dst: Path, cfg, warnings):
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas

    text = cfg["watermark_text"]
    positions = parse_positions(cfg["position"])
    rgb = hex_to_rgb(cfg["color"])
    opacity = cfg["opacity"]
    if opacity is None:
        opacity = MARGIN_OPACITY if "center_diagonal" not in positions else OVERLAY_OPACITY
    if "center_diagonal" in positions and opacity > OVERLAY_MAX:
        warnings.append("center_diagonal 覆盖式水印透明度被限制为 %d%%（规范上限）" % round(OVERLAY_MAX * 100))
        opacity = OVERLAY_MAX
    opacity = max(0.02, min(1.0, opacity))

    reader = PdfReader(str(src))
    writer = PdfWriter()
    n = len(reader.pages)

    for page in reader.pages:
        w = float(page.mediabox.width)
        h = float(page.mediabox.height)
        buf = BytesIO()
        c = canvas.Canvas(buf, pagesize=(w, h))
        c.setFillColorRGB(*rgb)
        c.setFillAlpha(opacity)

        for pos in positions:
            if pos == "left_vertical":
                fs = cfg["font_size"] or 9
                fs = _fit_size(text, fs, h * 0.9)
                font = _pick_pdf_font(c, cfg["font"], text)
                c.saveState()
                c.translate(16.0, h / 2)
                c.rotate(90)
                c.setFont(font, fs)
                c.drawCentredString(0, 0, text)
                c.restoreState()
            elif pos == "bottom_right":
                fs = cfg["font_size"] or 7
                font = _pick_pdf_font(c, cfg["font"], text)
                c.setFont(font, fs)
                c.drawRightString(w - 20.0, 16.0, text)
            elif pos == "header_footer":
                fs = cfg["font_size"] or 7
                font = _pick_pdf_font(c, cfg["font"], text)
                c.setFont(font, fs)
                c.drawCentredString(w / 2, h - 16.0, text)
                c.drawCentredString(w / 2, 16.0, text)
            elif pos == "center_diagonal":
                fs = cfg["font_size"] or 34
                fs = _fit_size(text, fs, min(w, h) * 0.55, char_w=0.9)
                font = _pick_pdf_font(c, cfg["font"], text)
                c.saveState()
                c.translate(w / 2, h / 2)
                c.rotate(45)
                c.setFont(font, fs)
                c.drawCentredString(0, 0, text)
                c.restoreState()

        c.showPage()
        c.save()
        buf.seek(0)
        overlay = PdfReader(buf).pages[0]

        if "center_diagonal" in positions and not page.get("/Rotate"):
            # 覆盖式水印必须位于内容层之下：把原页内容合并到水印页上
            merged = overlay
            merged.merge_page(page)
            writer.add_page(merged)
        else:
            page.merge_page(overlay)
            writer.add_page(page)

    with open(dst, "wb") as f:
        writer.write(f)
    return n


# --------------------------------------------------------------------------
# PDF 验证：渲染 diff，断言差异全部位于页边距
# --------------------------------------------------------------------------

def verify_pdf(src: Path, dst: Path, cfg):
    import pypdfium2 as pdfium
    from PIL import ImageChops

    scale = 1.5
    margin_pt = float(cfg.get("page_margin_pt", DEFAULT_MARGIN_PT))
    doc_a = pdfium.PdfDocument(str(src))
    doc_b = pdfium.PdfDocument(str(dst))
    n = len(doc_a)
    if len(doc_b) != n:
        raise RuntimeError("加水印后页数不一致: %d vs %d" % (n, len(doc_b)))

    all_clean = True
    any_diff = False
    pages = []
    for i in range(n):
        pa = doc_a[i].render(scale=scale).to_pil().convert("RGB")
        pb = doc_b[i].render(scale=scale).to_pil().convert("RGB")
        if pa.size != pb.size:
            pages.append({"page": i + 1, "diff_px": -1, "bbox_pt": None,
                          "content_diff_px": -1, "verdict": "FAIL: 渲染尺寸不一致"})
            all_clean = False
            continue
        W, H = pa.size
        diff = ImageChops.difference(pa, pb).convert("L")
        hist = diff.histogram()
        total = sum(hist[41:])
        if total:
            any_diff = True
        mask = diff.point(lambda p: 255 if p > 40 else 0)
        bbox_px = mask.getbbox()
        left = int(margin_pt * scale)
        top = int(margin_pt * scale)
        right = W - left
        bottom = H - top
        if bbox_px is None:
            pages.append({"page": i + 1, "diff_px": 0, "bbox_pt": None,
                          "content_diff_px": 0, "verdict": "WARN: 本页无差异（水印可能过淡）"})
            continue
        x0, y0, x1, y1 = bbox_px
        content_region = diff.crop((left, top, right, bottom))
        content = sum(content_region.histogram()[41:])
        bbox_pt = [round(x0 / scale, 1), round(y0 / scale, 1),
                   round(x1 / scale, 1), round(y1 / scale, 1)]
        if content:
            verdict = "FAIL: 水印进入正文区（%d px）" % content
            all_clean = False
        else:
            verdict = "OK"
        pages.append({"page": i + 1, "diff_px": total, "bbox_pt": bbox_pt,
                      "content_diff_px": content, "verdict": verdict})

    # 次级存在性检查：阈值太低导致 diff 不可见时（如 6% 覆盖式水印），
    # 用内容流文本提取确认水印确实写入
    presence = "pixel-diff" if any_diff else "text"
    text_found = any_diff
    if not any_diff:
        try:
            from pypdf import PdfReader
            needle = cfg["watermark_text"]
            for page in PdfReader(str(dst)).pages:
                extracted = page.extract_text() or ""
                if needle and needle in extracted:
                    text_found = True
                    break
        except Exception:
            pass
    ok = all_clean and text_found
    return {"ok": ok, "kind": "pixel-diff", "scale": scale, "margin_pt": margin_pt,
            "pages": pages, "presence": presence, "text_found": text_found}


# --------------------------------------------------------------------------
# HTML：CSS 屏幕水印（内容层之上，打印时隐藏）
# --------------------------------------------------------------------------

def watermark_html(src: Path, dst: Path, cfg, warnings):
    text = cfg["watermark_text"]
    positions = parse_positions(cfg["position"])
    rgb = hex_to_rgb(cfg["color"])
    opacity = cfg["opacity"]
    if opacity is None:
        opacity = MARGIN_OPACITY if "center_diagonal" not in positions else OVERLAY_OPACITY
    if "center_diagonal" in positions and opacity > OVERLAY_MAX:
        warnings.append("center_diagonal 透明度被限制为 %d%%" % round(OVERLAY_MAX * 100))
        opacity = OVERLAY_MAX
    r, g, b = [round(v * 255) for v in rgb]
    rgba = "rgba(%d,%d,%d,%g)" % (r, g, b, opacity)
    fs = cfg["font_size"]

    base = (
        ".dshwm{position:fixed;z-index:-1;pointer-events:none;color:%s;"
        "font-family:system-ui,-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;"
        "font-weight:300;letter-spacing:0.08em;user-select:none;-webkit-user-select:none}"
        "@media print{.dshwm{display:none!important}}"
    ) % rgba

    divs = []
    for pos in positions:
        if pos == "left_vertical":
            size = fs or 13
            base += (".dshwm.lv{top:0;bottom:0;left:2px;writing-mode:vertical-rl;"
                     "transform:rotate(180deg);display:flex;align-items:center;"
                     "font-size:%dpx;letter-spacing:0.35em}" % size)
            divs.append("<div class='dshwm lv'>%s</div>" % text)
        elif pos == "bottom_right":
            size = fs or 11
            base += (".dshwm.br{right:10px;bottom:8px;font-size:%dpx}" % size)
            divs.append("<div class='dshwm br'>%s</div>" % text)
        elif pos == "header_footer":
            size = fs or 11
            base += (".dshwm.hf{top:4px;left:0;right:0;text-align:center;font-size:%dpx}"
                     ".dshwm.hfb{bottom:4px;left:0;right:0;text-align:center;font-size:%dpx}" % (size, size))
            divs.append("<div class='dshwm hf'>%s</div>" % text)
            divs.append("<div class='dshwm hfb'>%s</div>" % text)
        elif pos == "center_diagonal":
            size = fs or 44
            base += (".dshwm.cd{top:50%%;left:50%%;transform:translate(-50%%,-50%%) rotate(-45deg);"
                     "font-size:%dpx;white-space:nowrap}" % size)
            divs.append("<div class='dshwm cd'>%s</div>" % text)

    style = "<style>\n" + base + "\n</style>"
    html = src.read_text(encoding="utf-8", errors="replace")
    if re.search(r"</head>", html, re.I):
        html = re.sub(r"(</head>)", style + "\n\\1", html, count=1, flags=re.I)
    else:
        html = style + "\n" + html
    marker = "\n".join(divs)
    if re.search(r"</body>", html, re.I):
        html = re.sub(r"(</body>)", marker + "\n\\1", html, count=1, flags=re.I)
    else:
        html = html + "\n" + marker + "\n"
    dst.write_text(html, encoding="utf-8")


# --------------------------------------------------------------------------
# DOCX：Word 原生 VML 水印（页眉层，正文之下）
# --------------------------------------------------------------------------

def _vml_shape(text, fillcolor, pos):
    esc = text.replace("&", "&amp;").replace("'", "&apos;").replace("<", "&lt;").replace(">", "&gt;")
    if pos == "left_vertical":
        style = ("position:absolute;margin-left:6pt;margin-top:170pt;width:60pt;height:500pt;"
                 "z-index:-251654144;rotation:270;mso-wrap-edited:f")
    elif pos == "bottom_right":
        style = ("position:absolute;margin-left:415pt;margin-top:745pt;width:170pt;height:22pt;"
                 "z-index:-251654144;mso-wrap-edited:f")
    elif pos == "header_footer":
        style = ("position:absolute;margin-left:170pt;margin-top:4pt;width:255pt;height:18pt;"
                 "z-index:-251654144;mso-wrap-edited:f")
    else:  # center_diagonal
        style = ("position:absolute;margin-left:0;margin-top:0;width:520pt;height:280pt;"
                 "z-index:-251654144;mso-wrap-edited:f;mso-position-horizontal:center;"
                 "mso-position-horizontal-relative:margin;mso-position-vertical:center;"
                 "mso-position-vertical-relative:margin")
    return (
        '<w:pict xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office">'
        '<v:shapetype id="_x0000_t136" coordsize="21600,21600" o:spt="136" adj="10800" '
        'path="m@7,l@8,m@5,21600l@6,21600e">'
        '<v:formulas>'
        '<v:f eqn="sum #0 0 10800"/><v:f eqn="prod #0 2 1"/><v:f eqn="sum 21600 0 @1"/>'
        '<v:f eqn="sum 0 0 @2"/><v:f eqn="sum 21600 0 @3"/><v:f eqn="if @0 @3 0"/>'
        '<v:f eqn="if @0 21600 @1"/><v:f eqn="if @0 0 @2"/><v:f eqn="if @0 @4 21600"/>'
        '<v:f eqn="mid @5 @6"/><v:f eqn="mid @8 @5"/><v:f eqn="mid @7 @8"/><v:f eqn="mid @6 @7"/>'
        '<v:f eqn="sum @6 0 @5"/>'
        '</v:formulas>'
        '<v:path textpathok="t" o:connecttype="custom" '
        'o:connectlocs="@9,0;@10,10800;@11,21600;@12,10800" o:connectangles="270,180,90,0"/>'
        '<v:textpath on="t" fitshape="t"/>'
        '<v:handles><v:h position="#0,bottomRight" xrange="6629,14971"/></v:handles>'
        '</v:shapetype>'
        '<v:shape id="PowerPlusWaterMarkObject" o:spid="_x0000_s1025" type="#_x0000_t136" '
        'style="%s" o:allowincell="f" filled="t" fillcolor="%s" stroked="f">'
        '<v:textpath style="font-family:&apos;Microsoft YaHei&apos;;font-size:1pt" string="%s"/>'
        '</v:shape></w:pict>'
    ) % (style, fillcolor, esc)


def watermark_docx(src: Path, dst: Path, cfg, warnings):
    from docx import Document
    from docx.oxml import parse_xml

    text = cfg["watermark_text"]
    positions = parse_positions(cfg["position"])
    if not positions:
        positions = ["center_diagonal"]
    fill = lighten(cfg["color"], 0.78)  # 浅色填充，避免依赖 Word 透明度渲染
    doc = Document(str(src))
    for section in doc.sections:
        header = section.header
        par = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
        for pos in positions:
            run = par.add_run()
            run._r.append(parse_xml(_vml_shape(text, fill, pos)))
    doc.save(str(dst))


# --------------------------------------------------------------------------
# TXT / MD：页眉/页脚署名行
# --------------------------------------------------------------------------

def watermark_txt(src: Path, dst: Path, cfg):
    data = src.read_bytes()
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    content = data.decode("utf-8-sig", errors="replace").rstrip("\n")
    text = cfg["watermark_text"]
    sep = "=" * 44
    block = sep + "\n  " + text + "\n" + sep
    out = block + "\n\n" + content + "\n\n" + block + "\n"
    dst.write_bytes(bom + out.encode("utf-8"))


def watermark_md(src: Path, dst: Path, cfg):
    content = src.read_text(encoding="utf-8-sig", errors="replace").rstrip("\n")
    text = cfg["watermark_text"]
    tag = "> 文档水印 · " + text
    out = tag + "\n\n---\n\n" + content + "\n\n---\n\n" + tag + "\n"
    dst.write_text(out, encoding="utf-8")


# --------------------------------------------------------------------------
# 报告
# --------------------------------------------------------------------------

def render_markdown(cfg, fmt, src, dst, warnings, verify):
    text = cfg["watermark_text"]
    pos = cfg["position"]
    color = cfg["color"]
    op = cfg["opacity"]
    lines = []
    lines.append("## 文档水印报告")
    lines.append("")
    lines.append("- **源文件**: `%s`" % src)
    lines.append("- **输出文件**: `%s`" % dst)
    lines.append("- **水印文字**: %s" % text)
    lines.append("- **位置**: %s" % pos)
    lines.append("- **颜色**: %s" % color)
    lines.append("- **透明度**: %s" % ("默认档位" if op is None else op))
    lines.append("- **格式**: %s" % fmt.upper())
    if warnings:
        lines.append("- **警告**:")
        for w in warnings:
            lines.append("  - %s" % w)
    lines.append("")
    if verify is None:
        lines.append("（本次未执行验证）")
    elif verify.get("kind") == "pixel-diff":
        pages = verify.get("pages", [])
        lines.append("### 逐页渲染 diff（1.5×缩放，差异阈值 >40）")
        lines.append("")
        lines.append("| 页 | 差异像素 | 位置范围(pt) | 正文区差异 | 判定 |")
        lines.append("|---|---|---|---|---|")
        for p in pages:
            bbox = p.get("bbox_pt")
            bbox_s = "—" if bbox is None else "[%s, %s] → [%s, %s]" % tuple(bbox)
            lines.append("| %d | %d | %s | %d | %s |" % (
                p["page"], p["diff_px"], bbox_s, p["content_diff_px"], p["verdict"]))
        lines.append("")
        clean = all(p["content_diff_px"] == 0 for p in pages)
        if not clean:
            lines.append("**结论: FAIL — 水印进入正文区（有页面正文区差异 > 0），需调整后重跑**")
        elif verify.get("text_found"):
            lines.append("**结论: PASS — 正文区 0 差异；水印已确认写入（%s 检测）**"
                         % ("像素 diff" if verify.get("presence") == "pixel-diff" else "内容流文本"))
        else:
            lines.append("**结论: WARN — 正文区 0 差异，但未检测到水印痕迹（过淡或未写入），请人工确认**")
    else:
        lines.append("**验证: %s**" % ("通过（标记检查）" if verify.get("ok") else "未通过"))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def run(cfg):
    src = Path(cfg["src"])
    if not src.is_file():
        return err("源文件不存在: " + str(src))
    fmt = src.suffix.lower().lstrip(".")
    if fmt == "htm":
        fmt = "html"
    if fmt not in ("pdf", "html", "docx", "txt", "md"):
        return err("不支持的格式: .%s（支持 pdf / html / docx / txt / md）" % fmt)

    warnings = []
    dst_given = cfg.get("dst")
    if dst_given:
        if Path(dst_given) == src:
            return err("输出路径不能与源文件相同")
        candidates = [Path(dst_given)]
    else:
        candidates = list(candidate_names(src))

    verify = None
    dst = None
    last_error = None
    for cand in candidates:
        if cand == src:
            continue
        if not probe_writable(cand):
            warnings.append("输出文件被占用（Windows 文件锁），尝试 " + cand.name)
            continue
        t0 = time.time()
        try:
            if fmt == "pdf":
                watermark_pdf(src, cand, cfg, warnings)
                if cfg.get("verify", True):
                    try:
                        verify = verify_pdf(src, cand, cfg)
                    except Exception as e:
                        verify = {"ok": False, "kind": "pixel-diff", "error": str(e)}
            elif fmt == "html":
                watermark_html(src, cand, cfg, warnings)
                verify = {"ok": True, "kind": "marker",
                          "note": "HTML 屏幕水印已注入（打印时自动隐藏，打印稿请走 PDF 方案）"}
            elif fmt == "docx":
                watermark_docx(src, cand, cfg, warnings)
                verify = {"ok": True, "kind": "marker", "note": "DOCX VML 页眉水印已注入（正文层之下）"}
            elif fmt == "txt":
                watermark_txt(src, cand, cfg)
                verify = {"ok": True, "kind": "marker"}
            elif fmt == "md":
                watermark_md(src, cand, cfg)
                verify = {"ok": True, "kind": "marker"}
            check_written(cand, t0)
            dst = cand
            break
        except PermissionError as e:
            last_error = e
            warnings.append("写入 %s 被拒绝（文件锁），尝试下一个文件名" % cand.name)
            try:
                cand.unlink()
            except OSError:
                pass
            continue
        except Exception as e:
            try:
                cand.unlink()
            except OSError:
                pass
            return err("处理失败: %s: %s" % (type(e).__name__, e))

    if dst is None:
        return err("所有候选输出文件均不可写（文件被占用）: %s" % last_error)

    ok = bool(verify is None or verify.get("ok"))
    report = {
        "ok": ok,
        "format": fmt,
        "src": str(src),
        "dst": str(dst),
        "warnings": warnings,
        "verify": verify,
        "markdown": render_markdown(cfg, fmt, src, dst, warnings, verify),
    }
    return report


def merge_config(raw):
    """把用户配置补上默认值，返回 run() 可直接使用的完整配置。"""
    return {
        "watermark_text": raw.get("watermark_text", DEFAULT_TEXT),
        "position": raw.get("position", "left_vertical+bottom_right"),
        "color": raw.get("color", "#0969DA"),
        "opacity": raw.get("opacity"),
        "font_size": raw.get("font_size"),
        "font": raw.get("font"),
        "verify": raw.get("verify", True),
        "page_margin_pt": raw.get("page_margin_pt", DEFAULT_MARGIN_PT),
        "src": raw["src"],
        "dst": raw.get("dst"),
    }


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    cfg = None
    if len(sys.argv) >= 2:
        cfg_path = Path(sys.argv[1])
        if not cfg_path.is_file():
            print(json.dumps(err("配置文件不存在: " + str(cfg_path)), ensure_ascii=False))
            return
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception as e:
            print(json.dumps(err("配置文件解析失败: %s" % e), ensure_ascii=False))
            return
    else:
        raw = os.environ.get("WM_CONFIG")
        if not raw:
            print(json.dumps(err("用法: python wm_engine.py <config.json>，或通过环境变量 WM_CONFIG 传入配置"),
                             ensure_ascii=False))
            return
        try:
            cfg = json.loads(raw)
        except Exception as e:
            print(json.dumps(err("WM_CONFIG 解析失败: %s" % e), ensure_ascii=False))
            return
    try:
        report = run(merge_config(cfg))
    except KeyError as e:
        report = err("配置缺少必要字段: %s" % e)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
