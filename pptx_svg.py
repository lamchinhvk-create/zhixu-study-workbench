"""纯 Python PPTX 单页视觉渲染器（输出高保真 SVG）。

用于在无 PowerPoint/WPS COM 环境（如 Vercel Linux 云端或无 Office 本机）下，
将幻灯片还原为包含背景、版式装饰、图片、表格、矢量图形/箭头、组合形状与文字排版的 SVG。
仅依赖 python-pptx、lxml 与 Pillow，无需新增系统或 Python 依赖。
"""
from __future__ import annotations

import base64
import io
import math
import re
from pathlib import Path
from typing import BinaryIO
from xml.sax.saxutils import escape

from PIL import Image
from pptx import Presentation
from pptx.enum.dml import MSO_COLOR_TYPE, MSO_FILL, MSO_THEME_COLOR
from pptx.enum.shapes import MSO_SHAPE, MSO_SHAPE_TYPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN

_EMU_PER_PX = 914400.0 / 96.0
_NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "a14": "http://schemas.microsoft.com/office/drawing/2010/main",
}
_DEFAULT_THEME = {
    "dk1": "#111827",
    "lt1": "#ffffff",
    "dk2": "#1f2937",
    "lt2": "#f3f4f6",
    "accent1": "#2563eb",
    "accent2": "#dc2626",
    "accent3": "#16a34a",
    "accent4": "#7c3aed",
    "accent5": "#0891b2",
    "accent6": "#ea580c",
    "hlink": "#2563eb",
    "folHlink": "#7c3aed",
}
_THEME_ENUM_TO_KEY = {
    MSO_THEME_COLOR.DARK_1: "dk1",
    MSO_THEME_COLOR.LIGHT_1: "lt1",
    MSO_THEME_COLOR.DARK_2: "dk2",
    MSO_THEME_COLOR.LIGHT_2: "lt2",
    MSO_THEME_COLOR.TEXT_1: "dk1",
    MSO_THEME_COLOR.BACKGROUND_1: "lt1",
    MSO_THEME_COLOR.TEXT_2: "dk2",
    MSO_THEME_COLOR.BACKGROUND_2: "lt2",
    MSO_THEME_COLOR.ACCENT_1: "accent1",
    MSO_THEME_COLOR.ACCENT_2: "accent2",
    MSO_THEME_COLOR.ACCENT_3: "accent3",
    MSO_THEME_COLOR.ACCENT_4: "accent4",
    MSO_THEME_COLOR.ACCENT_5: "accent5",
    MSO_THEME_COLOR.ACCENT_6: "accent6",
    MSO_THEME_COLOR.HYPERLINK: "hlink",
    MSO_THEME_COLOR.FOLLOWED_HYPERLINK: "folHlink",
}
_SCHEME_NAME_TO_KEY = {
    "tx1": "dk1",
    "bg1": "lt1",
    "tx2": "dk2",
    "bg2": "lt2",
    "dk1": "dk1",
    "lt1": "lt1",
    "dk2": "dk2",
    "lt2": "lt2",
    "accent1": "accent1",
    "accent2": "accent2",
    "accent3": "accent3",
    "accent4": "accent4",
    "accent5": "accent5",
    "accent6": "accent6",
    "hlink": "hlink",
    "folHlink": "folHlink",
}
_DIRECT_MIMES = {"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "image/svg+xml"}


def _px(emu: int | float | None) -> float:
    return float(emu or 0) / _EMU_PER_PX


def _pt_px(emu: int | float | None) -> float:
    return float(emu or 0) / 12700.0 * (96.0 / 72.0)


def _hex_color(value: str | None) -> str | None:
    return "#" + value.lower() if value and re.fullmatch(r"[0-9a-fA-F]{6}", value) else None


def _extract_theme_colors(prs: Presentation) -> dict[str, str]:
    colors = dict(_DEFAULT_THEME)
    try:
        master = prs.slide_masters[0]
        for rel in master.part.rels.values():
            if "theme" in (rel.reltype or ""):
                from lxml import etree
                root = etree.fromstring(
                    rel.target_part.blob, parser=etree.XMLParser(resolve_entities=False, no_network=True)
                )
                scheme = root.find(".//a:clrScheme", _NS)
                if scheme is not None:
                    for child in scheme:
                        tag = child.tag.split("}")[-1]
                        srgb = child.find("a:srgbClr", _NS)
                        sys_clr = child.find("a:sysClr", _NS)
                        color = _hex_color(srgb.get("val")) if srgb is not None else None
                        if color is None and sys_clr is not None:
                            color = _hex_color(sys_clr.get("lastClr"))
                        if color is not None:
                            colors[tag] = color
                break
    except Exception:
        pass
    return colors


def _apply_brightness(hex_color: str, brightness: float | None) -> str:
    if not hex_color or not hex_color.startswith("#") or len(hex_color) != 7 or not brightness:
        return hex_color
    try:
        r = int(hex_color[1:3], 16)
        g = int(hex_color[3:5], 16)
        b = int(hex_color[5:7], 16)
        factor = float(brightness)
        if factor > 0:
            r = round(r + (255 - r) * factor)
            g = round(g + (255 - g) * factor)
            b = round(b + (255 - b) * factor)
        else:
            r = round(r * (1.0 + factor))
            g = round(g * (1.0 + factor))
            b = round(b * (1.0 + factor))
        r = max(0, min(255, r))
        g = max(0, min(255, g))
        b = max(0, min(255, b))
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return hex_color


def _resolve_color_format(cf, theme: dict[str, str]) -> str | None:
    if cf is None:
        return None
    try:
        ctype = cf.type
        if ctype == MSO_COLOR_TYPE.RGB and cf.rgb is not None:
            return "#" + str(cf.rgb).lower()
        if ctype == MSO_COLOR_TYPE.SCHEME:
            key = _THEME_ENUM_TO_KEY.get(cf.theme_color)
            if key:
                base = theme.get(key, "#111827")
                try:
                    return _apply_brightness(base, cf.brightness)
                except Exception:
                    return base
    except Exception:
        pass
    return None


def _resolve_xml_color(el, theme: dict[str, str]) -> str | None:
    if el is None:
        return None
    srgb = el.find("a:srgbClr", _NS)
    if srgb is not None:
        return _hex_color(srgb.get("val"))
    scheme = el.find("a:schemeClr", _NS)
    if scheme is not None and scheme.get("val"):
        key = _SCHEME_NAME_TO_KEY.get(scheme.get("val"), scheme.get("val"))
        base = theme.get(key)
        if base:
            lum_mod = scheme.find("a:lumMod", _NS)
            lum_off = scheme.find("a:lumOff", _NS)
            if lum_off is not None and lum_off.get("val"):
                try:
                    return _apply_brightness(base, int(lum_off.get("val")) / 100000.0)
                except Exception:
                    pass
            if lum_mod is not None and lum_mod.get("val"):
                try:
                    mod = int(lum_mod.get("val")) / 100000.0
                    if mod < 1.0:
                        return _apply_brightness(base, mod - 1.0)
                except Exception:
                    pass
        return base
    return None


def _image_data_uri(
    blob: bytes,
    content_type: str,
    crop: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0),
) -> str | None:
    mime = (content_type or "").lower().split(";")[0].strip()
    cl, ct, cr, cb = crop
    has_crop = any(abs(v) > 1e-4 for v in crop)
    if not has_crop and mime in _DIRECT_MIMES:
        if mime == "image/jpg":
            mime = "image/jpeg"
        return f"data:{mime};base64,{base64.b64encode(blob).decode('ascii')}"
    try:
        with Image.open(io.BytesIO(blob)) as im:
            if has_crop:
                w, h = im.size
                left = max(0, min(w - 1, int(round(w * max(0.0, cl)))))
                top = max(0, min(h - 1, int(round(h * max(0.0, ct)))))
                right = max(left + 1, min(w, int(round(w * (1.0 - max(0.0, cr))))))
                bottom = max(top + 1, min(h, int(round(h * (1.0 - max(0.0, cb))))))
                im = im.crop((left, top, right, bottom))
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        if mime in _DIRECT_MIMES:
            return f"data:{mime};base64,{base64.b64encode(blob).decode('ascii')}"
        return None


def _blip_data_uri(part, blip_el) -> str | None:
    if part is None or blip_el is None:
        return None
    embed = blip_el.get(f"{{{_NS['r']}}}embed")
    if not embed:
        return None
    try:
        rel = part.rels.get(embed)
        if rel is None:
            return None
        target = rel.target_part
        return _image_data_uri(target.blob, getattr(target, "content_type", "image/png"))
    except Exception:
        return None


def _background_svg(slide, width: float, height: float, theme: dict[str, str]) -> str:
    parts = [f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>']
    layout = getattr(slide, "slide_layout", None)
    master = getattr(layout, "slide_master", None) if layout is not None else None
    for container in (slide, layout, master):
        if container is None:
            continue
        try:
            bg = container.background
            fill = bg.fill
            if fill.type == MSO_FILL.SOLID:
                col = _resolve_color_format(fill.fore_color, theme)
                if col:
                    parts.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="{col}"/>')
                    return "\n".join(parts)
            bg_el = bg._element
            blip = bg_el.find(".//a:blipFill/a:blip", _NS)
            if blip is not None:
                uri = _blip_data_uri(container.part, blip)
                if uri:
                    parts.append(
                        f'<image x="0" y="0" width="{width}" height="{height}" '
                        f'preserveAspectRatio="xMidYMid slice" href="{uri}"/>'
                    )
                    return "\n".join(parts)
            solid = bg_el.find(".//a:solidFill", _NS)
            col = _resolve_xml_color(solid, theme)
            if col:
                parts.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="{col}"/>')
                return "\n".join(parts)
        except Exception:
            continue
    return "\n".join(parts)


def _omath_to_text(node) -> str:
    tag = node.tag.split("}")[-1]
    if tag == "t":
        return node.text or ""
    if tag == "f":
        num = node.find("m:num", _NS)
        den = node.find("m:den", _NS)
        return f"({_omath_to_text(num)})/({_omath_to_text(den)})"
    if tag == "sSup":
        e = node.find("m:e", _NS)
        sup = node.find("m:sup", _NS)
        return f"{_omath_to_text(e)}^{_omath_to_text(sup)}"
    if tag == "sSub":
        e = node.find("m:e", _NS)
        sub = node.find("m:sub", _NS)
        return f"{_omath_to_text(e)}_{_omath_to_text(sub)}"
    if tag == "sSubSup":
        e = node.find("m:e", _NS)
        sub = node.find("m:sub", _NS)
        sup = node.find("m:sup", _NS)
        return f"{_omath_to_text(e)}_{_omath_to_text(sub)}^{_omath_to_text(sup)}"
    if tag == "rad":
        e = node.find("m:e", _NS)
        return f"√({_omath_to_text(e)})"
    return "".join(_omath_to_text(child) for child in node)


def _paragraph_spans(paragraph, default_size_px: float, default_color: str, theme: dict[str, str]):
    """返回 [(text, size_px, color, bold, italic), ...]。"""
    spans: list[tuple[str, float, str, bool, bool]] = []
    p_el = paragraph._p
    p_pr = p_el.find("a:pPr", _NS)
    p_def_rpr = p_pr.find("a:defRPr", _NS) if p_pr is not None else None

    # Bullet prefix
    bullet = ""
    if p_pr is not None and p_pr.find("a:buNone", _NS) is None:
        bu_char = p_pr.find("a:buChar", _NS)
        bu_auto = p_pr.find("a:buAutoNum", _NS)
        if bu_char is not None and bu_char.get("char"):
            bullet = bu_char.get("char") + " "
        elif bu_auto is not None:
            bullet = "• "

    p_size = default_size_px
    if p_def_rpr is not None and p_def_rpr.get("sz"):
        try:
            p_size = int(p_def_rpr.get("sz")) / 100.0 * (96.0 / 72.0)
        except Exception:
            pass
    p_color = default_color
    if p_def_rpr is not None:
        c = _resolve_xml_color(p_def_rpr.find("a:solidFill", _NS), theme)
        if c:
            p_color = c

    def extract_rpr(rpr, fallback_sz: float, fallback_col: str):
        sz = fallback_sz
        col = fallback_col
        bold = False
        italic = False
        if rpr is not None:
            if rpr.get("sz"):
                try:
                    sz = int(rpr.get("sz")) / 100.0 * (96.0 / 72.0)
                except Exception:
                    pass
            c = _resolve_xml_color(rpr.find("a:solidFill", _NS), theme)
            if c:
                col = c
            bold = rpr.get("b") == "1"
            italic = rpr.get("i") == "1"
        return sz, col, bold, italic

    if bullet and (paragraph.text or "").strip():
        spans.append((bullet, p_size, p_color, False, False))

    for child in p_el:
        ctag = child.tag.split("}")[-1]
        if ctag == "r":
            t_el = child.find("a:t", _NS)
            txt = t_el.text if t_el is not None and t_el.text else ""
            if txt:
                sz, col, bold, italic = extract_rpr(child.find("a:rPr", _NS), p_size, p_color)
                spans.append((txt, sz, col, bold, italic))
        elif ctag == "br":
            spans.append(("\n", p_size, p_color, False, False))
        elif ctag == "fld":
            t_el = child.find("a:t", _NS)
            txt = t_el.text if t_el is not None and t_el.text else ""
            if txt:
                sz, col, bold, italic = extract_rpr(child.find("a:rPr", _NS), p_size, p_color)
                spans.append((txt, sz, col, bold, italic))
        elif ctag in ("m", "oMath", "oMathPara"):
            mtxt = _omath_to_text(child).strip()
            if mtxt:
                spans.append((mtxt, p_size, p_color, False, True))
        else:
            # Handle a14:m or mc:AlternateContent containing math
            for math_node in child.findall(".//m:oMath", _NS):
                mtxt = _omath_to_text(math_node).strip()
                if mtxt:
                    spans.append((mtxt, p_size, p_color, False, True))

    if not spans and paragraph.text:
        spans.append((paragraph.text, p_size, p_color, False, False))
    return spans


def _char_width(ch: str, font_px: float) -> float:
    code = ord(ch)
    if (0x3000 <= code <= 0x9FFF) or (0xFF00 <= code <= 0xFFEF):
        return font_px * 1.02
    if ch == " ":
        return font_px * 0.30
    return font_px * 0.56


def _wrap_spans(spans: list[tuple[str, float, str, bool, bool]], max_w: float):
    """将 spans 按 max_w 折行，返回 [ [(text, sz, col, bold, italic), ...], ... ]。"""
    lines: list[list[tuple[str, float, str, bool, bool]]] = [[]]
    cur_w = 0.0
    limit = max(24.0, max_w)
    for text, sz, col, bold, italic in spans:
        scale = 1.04 if bold else 1.0
        parts = text.split("\n")
        for p_idx, part in enumerate(parts):
            if p_idx > 0:
                lines.append([])
                cur_w = 0.0
            buf = ""
            buf_w = 0.0
            for ch in part:
                cw = _char_width(ch, sz) * scale
                if cur_w + buf_w + cw > limit and (cur_w + buf_w) > 0:
                    if buf:
                        lines[-1].append((buf, sz, col, bold, italic))
                        buf = ""
                        buf_w = 0.0
                    lines.append([])
                    cur_w = 0.0
                    if ch == " ":
                        continue
                buf += ch
                buf_w += cw
            if buf:
                lines[-1].append((buf, sz, col, bold, italic))
                cur_w += buf_w
    return lines


def _default_text_style(shape, theme: dict[str, str]) -> tuple[float, str]:
    default_px = 18.0
    default_color = theme.get("dk1", "#111827")
    try:
        if getattr(shape, "is_placeholder", False):
            ptype = str(shape.placeholder_format.type)
            if "TITLE" in ptype:
                default_px = 34.0 if "CENTER" in ptype else 30.0
            elif "SUBTITLE" in ptype:
                default_px = 20.0
    except Exception:
        pass
    try:
        if shape.fill.type == MSO_FILL.SOLID:
            bg = _resolve_color_format(shape.fill.fore_color, theme)
            if bg and len(bg) == 7:
                r, g, b = int(bg[1:3], 16), int(bg[3:5], 16), int(bg[5:7], 16)
                if (0.299 * r + 0.587 * g + 0.114 * b) < 135:
                    default_color = "#ffffff"
    except Exception:
        pass
    return default_px, default_color


def _render_text_frame(
    tf,
    x: float,
    y: float,
    w: float,
    h: float,
    default_px: float,
    default_color: str,
    theme: dict[str, str],
    clip_id: str | None = None,
) -> str:
    if tf is None or w <= 2 or h <= 2:
        return ""
    ml = _px(getattr(tf, "margin_left", 0)) if getattr(tf, "margin_left", None) is not None else 7.0
    mr = _px(getattr(tf, "margin_right", 0)) if getattr(tf, "margin_right", None) is not None else 7.0
    mt = _px(getattr(tf, "margin_top", 0)) if getattr(tf, "margin_top", None) is not None else 4.0
    mb = _px(getattr(tf, "margin_bottom", 0)) if getattr(tf, "margin_bottom", None) is not None else 4.0
    inner_w = max(12.0, w - ml - mr)

    rendered_lines = []
    for para in tf.paragraphs:
        spans = _paragraph_spans(para, default_px, default_color, theme)
        align = "start"
        if para.alignment == PP_ALIGN.CENTER:
            align = "middle"
        elif para.alignment == PP_ALIGN.RIGHT:
            align = "end"
        if not spans:
            rendered_lines.append(([], default_px * 1.25, align))
            continue
        wrapped = _wrap_spans(spans, inner_w)
        for line_spans in wrapped:
            max_sz = max((s[1] for s in line_spans), default=default_px)
            rendered_lines.append((line_spans, max_sz * 1.32, align))

    # Drop trailing empty lines if multiple
    while len(rendered_lines) > 1 and not rendered_lines[-1][0]:
        rendered_lines.pop()
    if not any(item[0] for item in rendered_lines):
        return ""

    total_h = sum(item[1] for item in rendered_lines)
    anchor = getattr(tf, "vertical_anchor", None)
    if anchor == MSO_ANCHOR.MIDDLE:
        cur_y = y + max(mt, (h - total_h) / 2.0)
    elif anchor == MSO_ANCHOR.BOTTOM:
        cur_y = y + max(mt, h - mb - total_h)
    else:
        cur_y = y + mt

    out = []
    for line_spans, line_h, align in rendered_lines:
        if line_spans:
            if align == "middle":
                tx = x + w / 2.0
            elif align == "end":
                tx = x + w - mr
            else:
                tx = x + ml
            max_sz = max(s[1] for s in line_spans)
            baseline = cur_y + max_sz * 0.92
            tspans = []
            for seg_text, sz, col, bold, italic in line_spans:
                weight = ' font-weight="700"' if bold else ""
                style = ' font-style="italic"' if italic else ""
                tspans.append(
                    f'<tspan font-size="{sz:.1f}" fill="{col}"{weight}{style}>'
                    f'{escape(seg_text)}</tspan>'
                )
            out.append(
                f'<text x="{tx:.1f}" y="{baseline:.1f}" text-anchor="{align}" '
                f'xml:space="preserve">{"".join(tspans)}</text>'
            )
        cur_y += line_h
        if cur_y > y + h + 8:
            break

    body = "\n".join(out)
    if clip_id:
        return f'<g clip-path="url(#{clip_id})">{body}</g>'
    return body


def _shape_fill_and_stroke(shape, theme: dict[str, str]) -> tuple[str, str, float, str]:
    fill_val = "none"
    try:
        if shape.fill.type == MSO_FILL.SOLID:
            col = _resolve_color_format(shape.fill.fore_color, theme)
            if col:
                fill_val = col
    except Exception:
        pass

    stroke_val = "none"
    stroke_w = 0.0
    dash = ""
    try:
        ln = shape.line
        if ln is not None and ln.fill.type == MSO_FILL.SOLID:
            scol = _resolve_color_format(ln.color, theme)
            if scol:
                stroke_val = scol
                stroke_w = max(0.8, _px(ln.width)) if ln.width else 1.25
        else:
            ln_el = shape._element.find(".//p:spPr/a:ln", _NS)
            if ln_el is not None and ln_el.find("a:noFill", _NS) is None:
                scol = _resolve_xml_color(ln_el.find("a:solidFill", _NS), theme)
                if scol:
                    stroke_val = scol
                    w_attr = ln_el.get("w")
                    stroke_w = max(0.8, _px(int(w_attr))) if w_attr else 1.25
                prst = ln_el.find("a:prstDash", _NS)
                if prst is not None and prst.get("val") in ("dash", "lgDash", "sysDash"):
                    dash = ' stroke-dasharray="6 4"'
                elif prst is not None and prst.get("val") in ("dot", "sysDot"):
                    dash = ' stroke-dasharray="2 3"'
    except Exception:
        pass
    return fill_val, stroke_val, stroke_w, dash


def _line_ends(shape) -> tuple[bool, bool]:
    try:
        ln_el = shape._element.find(".//p:spPr/a:ln", _NS)
        if ln_el is None:
            return False, False
        head = ln_el.find("a:headEnd", _NS)
        tail = ln_el.find("a:tailEnd", _NS)
        has_head = head is not None and (head.get("type") or "none") != "none"
        has_tail = tail is not None and (tail.get("type") or "none") != "none"
        return has_head, has_tail
    except Exception:
        return False, False


def _cust_geom_path(shape, x: float, y: float, w: float, h: float) -> str | None:
    try:
        cust = shape._element.find(".//p:spPr/a:custGeom", _NS)
        if cust is None:
            return None
        path_el = cust.find("a:pathLst/a:path", _NS)
        if path_el is None:
            return None
        pw = float(path_el.get("w") or 1)
        ph = float(path_el.get("h") or 1)
        if pw <= 0 or ph <= 0:
            return None
        sx, sy = w / pw, h / ph
        cmds = []
        for cmd in path_el:
            tag = cmd.tag.split("}")[-1]
            if tag == "moveTo":
                pt = cmd.find("a:pt", _NS)
                if pt is not None:
                    cmds.append(f"M {x + float(pt.get('x', 0)) * sx:.1f} {y + float(pt.get('y', 0)) * sy:.1f}")
            elif tag == "lnTo":
                pt = cmd.find("a:pt", _NS)
                if pt is not None:
                    cmds.append(f"L {x + float(pt.get('x', 0)) * sx:.1f} {y + float(pt.get('y', 0)) * sy:.1f}")
            elif tag == "cubicBezTo":
                pts = cmd.findall("a:pt", _NS)
                if len(pts) == 3:
                    coords = " ".join(
                        f"{x + float(p.get('x', 0)) * sx:.1f} {y + float(p.get('y', 0)) * sy:.1f}" for p in pts
                    )
                    cmds.append("C " + coords)
            elif tag == "close":
                cmds.append("Z")
        return " ".join(cmds) if cmds else None
    except Exception:
        return None


def _render_table(shape, x: float, y: float, w: float, h: float, theme: dict[str, str], ctx: dict) -> str:
    table = shape.table
    col_widths = [_px(col.width) for col in table.columns]
    row_heights = [_px(row.height) for row in table.rows]
    total_cw = sum(col_widths) or 1.0
    total_rh = sum(row_heights) or 1.0
    sx = w / total_cw
    sy = h / total_rh
    col_widths = [cw * sx for cw in col_widths]
    row_heights = [rh * sy for rh in row_heights]

    col_xs = [x]
    for cw in col_widths[:-1]:
        col_xs.append(col_xs[-1] + cw)
    row_ys = [y]
    for rh in row_heights[:-1]:
        row_ys.append(row_ys[-1] + rh)

    out = []
    for r_idx, row in enumerate(table.rows):
        for c_idx, cell in enumerate(row.cells):
            if cell.is_spanned:
                continue
            span_w = sum(col_widths[c_idx:c_idx + max(1, cell.span_width)])
            span_h = sum(row_heights[r_idx:r_idx + max(1, cell.span_height)])
            cx, cy = col_xs[c_idx], row_ys[r_idx]
            fill = "#ffffff"
            try:
                if cell.fill.type == MSO_FILL.SOLID:
                    col = _resolve_color_format(cell.fill.fore_color, theme)
                    if col:
                        fill = col
                elif r_idx == 0:
                    fill = "#eef4f1"
            except Exception:
                pass
            out.append(
                f'<rect x="{cx:.1f}" y="{cy:.1f}" width="{span_w:.1f}" height="{span_h:.1f}" '
                f'fill="{fill}" stroke="#94a3b8" stroke-width="0.9"/>'
            )
            ctx["clip_seq"] += 1
            cid = f"tc_{ctx['clip_seq']}"
            ctx["defs"].append(
                f'<clipPath id="{cid}"><rect x="{cx:.1f}" y="{cy:.1f}" '
                f'width="{span_w:.1f}" height="{span_h:.1f}"/></clipPath>'
            )
            txt_color = "#111827"
            if len(fill) == 7:
                rr, gg, bb = int(fill[1:3], 16), int(fill[3:5], 16), int(fill[5:7], 16)
                if (0.299 * rr + 0.587 * gg + 0.114 * bb) < 135:
                    txt_color = "#ffffff"
            out.append(_render_text_frame(cell.text_frame, cx, cy, span_w, span_h, 13.0, txt_color, theme, cid))
    return "\n".join(out)


def _render_shape(
    shape,
    theme: dict[str, str],
    ctx: dict,
    *,
    ox: float = 0.0,
    oy: float = 0.0,
    sx: float = 1.0,
    sy: float = 1.0,
) -> str:
    try:
        x = ox + _px(shape.left) * sx
        y = oy + _px(shape.top) * sy
        w = _px(shape.width) * sx
        h = _px(shape.height) * sy
    except Exception:
        return ""

    if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
        try:
            xfrm = shape._element.grpSpPr.xfrm
            ch_off = xfrm.chOff
            ch_ext = xfrm.chExt
            chx = _px(ch_off.x) if ch_off is not None else 0.0
            chy = _px(ch_off.y) if ch_off is not None else 0.0
            chw = _px(ch_ext.cx) if ch_ext is not None and ch_ext.cx else w
            chh = _px(ch_ext.cy) if ch_ext is not None and ch_ext.cy else h
            gsx = w / chw if chw else 1.0
            gsy = h / chh if chh else 1.0
        except Exception:
            chx, chy, gsx, gsy = 0.0, 0.0, sx, sy
        inner = []
        for child in shape.shapes:
            inner.append(
                _render_shape(
                    child, theme, ctx,
                    ox=x - chx * gsx, oy=y - chy * gsy, sx=gsx, sy=gsy,
                )
            )
        rot = getattr(shape, "rotation", 0.0) or 0.0
        content = "\n".join(part for part in inner if part)
        if abs(rot) > 0.1 and content:
            return f'<g transform="rotate({rot:.2f} {x + w / 2:.1f} {y + h / 2:.1f})">{content}</g>'
        return content

    parts: list[str] = []

    if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
        try:
            img = shape.image
            crop = (
                float(getattr(shape, "crop_left", 0.0) or 0.0),
                float(getattr(shape, "crop_top", 0.0) or 0.0),
                float(getattr(shape, "crop_right", 0.0) or 0.0),
                float(getattr(shape, "crop_bottom", 0.0) or 0.0),
            )
            uri = _image_data_uri(img.blob, img.content_type, crop)
            if uri:
                parts.append(
                    f'<image x="{x:.1f}" y="{y:.1f}" width="{max(1.0, w):.1f}" height="{max(1.0, h):.1f}" '
                    f'preserveAspectRatio="none" href="{uri}"/>'
                )
            else:
                parts.append(
                    f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(1.0, w):.1f}" height="{max(1.0, h):.1f}" '
                    f'fill="#f8fafc" stroke="#cbd5e1" stroke-dasharray="4 3"/>'
                    f'<text x="{x + w / 2:.1f}" y="{y + h / 2:.1f}" text-anchor="middle" '
                    f'font-size="11" fill="#64748b">[矢量图/公式 · 可下载原文件查看]</text>'
                )
        except Exception:
            pass
    elif getattr(shape, "has_table", False):
        parts.append(_render_table(shape, x, y, w, h, theme, ctx))
    elif shape.shape_type == MSO_SHAPE_TYPE.LINE:
        _fill, stroke, stroke_w, dash = _shape_fill_and_stroke(shape, theme)
        if stroke == "none":
            stroke = theme.get("dk1", "#111827")
            stroke_w = max(1.2, stroke_w)
        xfrm = shape._element.find(".//p:spPr/a:xfrm", _NS)
        flip_h = xfrm is not None and xfrm.get("flipH") == "1"
        flip_v = xfrm is not None and xfrm.get("flipV") == "1"
        x1, x2 = (x + w, x) if flip_h else (x, x + w)
        y1, y2 = (y + h, y) if flip_v else (y, y + h)
        has_head, has_tail = _line_ends(shape)
        markers = ""
        if has_head or has_tail:
            ctx["marker_seq"] += 1
            mid = f"arr_{ctx['marker_seq']}"
            ctx["defs"].append(
                f'<marker id="{mid}" viewBox="0 0 10 10" refX="9" refY="5" '
                f'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
                f'<path d="M 0 1 L 10 5 L 0 9 z" fill="{stroke}"/></marker>'
            )
            if has_tail:
                markers += f' marker-end="url(#{mid})"'
            if has_head:
                markers += f' marker-start="url(#{mid})"'
        parts.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{stroke}" stroke-width="{stroke_w:.2f}"{dash}{markers}/>'
        )
    else:
        fill, stroke, stroke_w, dash = _shape_fill_and_stroke(shape, theme)
        if fill != "none" or stroke != "none":
            sw_attr = f' stroke-width="{stroke_w:.2f}"' if stroke != "none" else ""
            cust_d = _cust_geom_path(shape, x, y, w, h)
            if cust_d:
                parts.append(f'<path d="{cust_d}" fill="{fill}" stroke="{stroke}"{sw_attr}{dash}/>')
            else:
                auto_type = None
                try:
                    if shape.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE:
                        auto_type = shape.auto_shape_type
                except Exception:
                    pass
                if auto_type == MSO_SHAPE.OVAL:
                    parts.append(
                        f'<ellipse cx="{x + w / 2:.1f}" cy="{y + h / 2:.1f}" rx="{w / 2:.1f}" ry="{h / 2:.1f}" '
                        f'fill="{fill}" stroke="{stroke}"{sw_attr}{dash}/>'
                    )
                elif auto_type == MSO_SHAPE.DIAMOND:
                    pts = f"{x + w / 2:.1f},{y:.1f} {x + w:.1f},{y + h / 2:.1f} {x + w / 2:.1f},{y + h:.1f} {x:.1f},{y + h / 2:.1f}"
                    parts.append(f'<polygon points="{pts}" fill="{fill}" stroke="{stroke}"{sw_attr}{dash}/>')
                else:
                    rx = min(w, h) * 0.14 if auto_type == MSO_SHAPE.ROUNDED_RECTANGLE else 0.0
                    rx_attr = f' rx="{rx:.1f}"' if rx > 0 else ""
                    parts.append(
                        f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(0.0, w):.1f}" height="{max(0.0, h):.1f}"'
                        f'{rx_attr} fill="{fill}" stroke="{stroke}"{sw_attr}{dash}/>'
                    )

        if getattr(shape, "has_text_frame", False):
            default_px, default_color = _default_text_style(shape, theme)
            ctx["clip_seq"] += 1
            cid = f"sc_{ctx['clip_seq']}"
            ctx["defs"].append(
                f'<clipPath id="{cid}"><rect x="{x - 4:.1f}" y="{y - 4:.1f}" '
                f'width="{max(1.0, w + 8):.1f}" height="{max(1.0, h + 12):.1f}"/></clipPath>'
            )
            txt_svg = _render_text_frame(shape.text_frame, x, y, w, h, default_px, default_color, theme, cid)
            if txt_svg:
                parts.append(txt_svg)

    body = "\n".join(p for p in parts if p)
    if not body:
        return ""
    rot = getattr(shape, "rotation", 0.0) or 0.0
    if abs(rot) > 0.1:
        return f'<g transform="rotate({rot:.2f} {x + w / 2:.1f} {y + h / 2:.1f})">{body}</g>'
    return body


def render_slide_svg(source: Path | bytes | BinaryIO, slide_number: int) -> bytes:
    """将 PPTX 指定页（1-based）渲染为高保真 SVG 字节串。"""
    stream: Path | str | BinaryIO
    if isinstance(source, (bytes, bytearray)):
        stream = io.BytesIO(source)
    elif isinstance(source, Path):
        stream = str(source)
    else:
        stream = source

    prs = Presentation(stream)
    total = len(prs.slides)
    if not 1 <= slide_number <= total:
        raise IndexError(f"slide {slide_number} out of range 1..{total}")

    slide = prs.slides[slide_number - 1]
    width = round(max(320.0, _px(prs.slide_width)), 1)
    height = round(max(180.0, _px(prs.slide_height)), 1)
    theme = _extract_theme_colors(prs)
    ctx: dict = {"defs": [], "clip_seq": 0, "marker_seq": 0}

    layers: list[str] = [_background_svg(slide, width, height, theme)]

    # Render non-placeholder master/layout decorations unless slide hides them
    show_master = slide._element.get("showMasterSp", "1") != "0"
    if show_master:
        layout = getattr(slide, "slide_layout", None)
        master = getattr(layout, "slide_master", None) if layout is not None else None
        for container in (master, layout):
            if container is None:
                continue
            for shape in container.shapes:
                if getattr(shape, "is_placeholder", False):
                    continue
                svg = _render_shape(shape, theme, ctx)
                if svg:
                    layers.append(svg)

    for shape in slide.shapes:
        svg = _render_shape(shape, theme, ctx)
        if svg:
            layers.append(svg)

    defs_block = f'<defs>{"".join(ctx["defs"])}</defs>' if ctx["defs"] else ""
    doc = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" '
        f'style="background:#ffffff;font-family:\'PingFang SC\',\'Microsoft YaHei\',\'Noto Sans CJK SC\',system-ui,sans-serif">'
        f'{defs_block}{"".join(layers)}</svg>'
    )
    return doc.encode("utf-8")
