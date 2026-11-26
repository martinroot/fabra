"""Bounded, offline logo SVG/PNG tools for Fabra's candidate sandbox."""
from __future__ import annotations

import hashlib
import html
import json
import math
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

TOOL_NAMES = frozenset({
    "logo.svg.generate", "logo.png.render", "logo.bundle.validate", "logo.bundle.zip",
})
BASE = "artifacts/logo_bundle"
MANIFEST = f"{BASE}/manifest.json"
BRAND_LIMIT = 64
MAX_BUNDLE_BYTES = 12 * 1024 * 1024
MAX_FILES = 24
BOLD_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
REGULAR_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
LAYOUTS = {
    "lockup": (1200, 360),
    "symbol": (360, 360),
    "wordmark": (1100, 280),
}
VARIANTS = (
    {"id": "nexus", "label": "Nexus", "motif": "connected nodes", "background": "#0B1424", "ink": "#F4F8FC", "accent": "#43E0BF", "accent2": "#62A0FF"},
    {"id": "orbit", "label": "Orbit", "motif": "concentric orbit", "background": "#F5F8FC", "ink": "#14223B", "accent": "#2F4FCB", "accent2": "#0F766E"},
    {"id": "signal", "label": "Signal", "motif": "routed signal", "background": "#1B1830", "ink": "#F9F7FF", "accent": "#C4A7FF", "accent2": "#67DDC2"},
)
ALLOWED_SVG_TAGS = {"svg", "title", "desc", "rect", "circle", "ellipse", "line", "polygon", "polyline", "text", "tspan"}


def _inside(root: Path, relative: str) -> Path:
    rel = str(relative or "").replace("\\", "/")
    parts = Path(rel).parts
    if not rel or rel.startswith("/") or ".." in parts or "" in parts:
        raise ValueError("invalid sandbox asset path")
    base = root.resolve()
    target = (base / rel).resolve()
    if base not in target.parents:
        raise ValueError("asset path escaped the sandbox")
    cursor = base
    for part in parts:
        cursor = cursor / part
        if cursor.exists() and cursor.is_symlink():
            raise ValueError("symlinked sandbox asset rejected")
    return target


def _write(root: Path, relative: str, data: bytes) -> dict[str, Any]:
    path = _inside(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(data) > MAX_BUNDLE_BYTES:
        raise ValueError("generated asset exceeds bundle limit")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return {"path": relative, "size": path.stat().st_size, "sha256": hashlib.sha256(data).hexdigest()}


def _write_json(root: Path, relative: str, value: dict[str, Any]) -> None:
    raw = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write(root, relative, raw)


def _brand(args: dict[str, Any]) -> str:
    value = str(args["brand_name"] if "brand_name" in args else "Fabra Test Logo").strip()
    if not 2 <= len(value) <= BRAND_LIMIT or not re.fullmatch(r"[\w .&'’\-]{2,64}", value, re.UNICODE):
        raise ValueError("brand_name must be 2..64 plain letters, numbers, spaces or simple punctuation")
    if not re.search(r"[A-Za-zА-Яа-яЁё]", value):
        raise ValueError("brand_name must contain letters")
    return value


def _rgb(value: str) -> tuple[int, int, int]:
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        raise ValueError("invalid palette color")
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def _luminance(color: str) -> float:
    vals = []
    for component in _rgb(color):
        c = component / 255.0
        vals.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]


def _contrast(a: str, b: str) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _icon_shapes(kind: str, x: float, y: float, size: float, palette: dict[str, str]) -> list[dict[str, Any]]:
    accent, accent2, ink = palette["accent"], palette["accent2"], palette["ink"]
    s = size
    if kind == "nexus":
        nodes = [(x + .29*s, y + .34*s), (x + .70*s, y + .34*s), (x + .29*s, y + .68*s), (x + .70*s, y + .68*s)]
        return [
            {"type": "rect", "x": x+.10*s, "y": y+.10*s, "width": .80*s, "height": .80*s, "rx": .22*s, "fill": "none", "stroke": accent, "stroke_width": .035*s},
            {"type": "line", "x1": nodes[0][0], "y1": nodes[0][1], "x2": nodes[1][0], "y2": nodes[1][1], "stroke": accent2, "stroke_width": .035*s},
            {"type": "line", "x1": nodes[0][0], "y1": nodes[0][1], "x2": nodes[2][0], "y2": nodes[2][1], "stroke": accent2, "stroke_width": .035*s},
            {"type": "line", "x1": nodes[2][0], "y1": nodes[2][1], "x2": nodes[3][0], "y2": nodes[3][1], "stroke": accent2, "stroke_width": .035*s},
            *[{"type": "circle", "cx": px, "cy": py, "r": .065*s, "fill": accent if i in (0, 3) else ink, "stroke": accent, "stroke_width": .012*s} for i, (px, py) in enumerate(nodes)],
        ]
    if kind == "orbit":
        return [
            {"type": "circle", "cx": x+.50*s, "cy": y+.50*s, "r": .35*s, "fill": "none", "stroke": accent, "stroke_width": .035*s},
            {"type": "ellipse", "cx": x+.50*s, "cy": y+.50*s, "rx": .24*s, "ry": .11*s, "fill": "none", "stroke": accent2, "stroke_width": .035*s},
            {"type": "rect", "x": x+.39*s, "y": y+.39*s, "width": .22*s, "height": .22*s, "rx": .055*s, "fill": ink, "stroke": accent, "stroke_width": .018*s},
            {"type": "circle", "cx": x+.77*s, "cy": y+.30*s, "r": .065*s, "fill": accent2, "stroke": accent2, "stroke_width": .01*s},
        ]
    if kind == "signal":
        bars = [(x+.20*s, y+.27*s, .54*s, .095*s, accent), (x+.20*s, y+.45*s, .39*s, .095*s, accent2), (x+.20*s, y+.63*s, .62*s, .095*s, ink)]
        shapes = [{"type": "rect", "x": bx, "y": by, "width": bw, "height": bh, "rx": bh/2, "fill": color, "stroke": color, "stroke_width": 0} for bx, by, bw, bh, color in bars]
        for bx, by, bw, bh, color in bars:
            shapes.append({"type": "circle", "cx": bx+bw+.075*s, "cy": by+bh/2, "r": .052*s, "fill": accent if color != accent else accent2, "stroke": "none", "stroke_width": 0})
        return shapes
    raise ValueError("unknown logo motif")


def _shape_svg(shape: dict[str, Any]) -> str:
    kind = shape["type"]
    fill = html.escape(str(shape.get("fill", "none")), quote=True)
    stroke = html.escape(str(shape.get("stroke", "none")), quote=True)
    width = f'{float(shape.get("stroke_width", 0)):.2f}'
    if kind == "rect":
        return (f'<rect x="{shape["x"]:.2f}" y="{shape["y"]:.2f}" width="{shape["width"]:.2f}" '
                f'height="{shape["height"]:.2f}" rx="{shape.get("rx", 0):.2f}" fill="{fill}" stroke="{stroke}" stroke-width="{width}"/>')
    if kind == "circle":
        return (f'<circle cx="{shape["cx"]:.2f}" cy="{shape["cy"]:.2f}" r="{shape["r"]:.2f}" '
                f'fill="{fill}" stroke="{stroke}" stroke-width="{width}"/>')
    if kind == "ellipse":
        return (f'<ellipse cx="{shape["cx"]:.2f}" cy="{shape["cy"]:.2f}" rx="{shape["rx"]:.2f}" ry="{shape["ry"]:.2f}" '
                f'fill="{fill}" stroke="{stroke}" stroke-width="{width}"/>')
    if kind == "line":
        return (f'<line x1="{shape["x1"]:.2f}" y1="{shape["y1"]:.2f}" x2="{shape["x2"]:.2f}" y2="{shape["y2"]:.2f}" '
                f'stroke="{stroke}" stroke-width="{width}" stroke-linecap="round"/>')
    raise ValueError("unsupported vector primitive")


def _svg(brand: str, variant: dict[str, str], layout: str) -> tuple[bytes, int, int]:
    width, height = LAYOUTS[layout]
    palette = variant
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" version="1.1" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img">',
        f'<title>{html.escape(brand)} — {html.escape(variant["label"])} {html.escape(layout)}</title>',
        f'<desc>Original geometric logo concept for {html.escape(brand)}.</desc>',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="{palette["background"]}"/>',
    ]
    if layout == "lockup":
        shapes = _icon_shapes(variant["id"], 42, 46, 268, palette)
        text_x, baseline, font_size = 360, 216, 72
        parts.extend(_shape_svg(s) for s in shapes)
        parts.append(f'<text x="{text_x}" y="{baseline}" font-family="Inter, DejaVu Sans, sans-serif" font-size="{font_size}" font-weight="700" letter-spacing="-1.2" fill="{palette["ink"]}">{html.escape(brand)}</text>')
    elif layout == "symbol":
        parts.extend(_shape_svg(s) for s in _icon_shapes(variant["id"], 24, 24, 312, palette))
    elif layout == "wordmark":
        parts.append(f'<rect x="48" y="75" width="9" height="130" rx="4.5" fill="{palette["accent"]}"/>')
        parts.append(f'<text x="88" y="181" font-family="Inter, DejaVu Sans, sans-serif" font-size="82" font-weight="700" letter-spacing="-1.4" fill="{palette["ink"]}">{html.escape(brand)}</text>')
    else:
        raise ValueError("unsupported logo layout")
    parts.append("</svg>\n")
    return "\n".join(parts).encode("utf-8"), width, height


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (BOLD_FONT, REGULAR_FONT):
        if path.is_file():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _png(brand: str, variant: dict[str, str], layout: str) -> tuple[bytes, int, int]:
    width, height = LAYOUTS[layout]
    scale = 2
    image = Image.new("RGB", (width*scale, height*scale), _rgb(variant["background"]))
    draw = ImageDraw.Draw(image)
    if layout == "lockup":
        shapes = _icon_shapes(variant["id"], 42*scale, 46*scale, 268*scale, variant)
        text_x, font_size = 360*scale, 72*scale
    elif layout == "symbol":
        shapes = _icon_shapes(variant["id"], 24*scale, 24*scale, 312*scale, variant)
        text_x, font_size = 0, 0
    elif layout == "wordmark":
        draw.rounded_rectangle((48*scale, 75*scale, 57*scale, 205*scale), radius=5*scale, fill=_rgb(variant["accent"]))
        shapes = []
        text_x, font_size = 88*scale, 82*scale
    else:
        raise ValueError("unsupported logo layout")
    for shape in shapes:
        kind = shape["type"]
        fill = None if shape.get("fill", "none") == "none" else _rgb(shape["fill"])
        stroke = None if shape.get("stroke", "none") == "none" else _rgb(shape["stroke"])
        line_width = max(1, round(float(shape.get("stroke_width", 0))*scale))
        if kind == "rect":
            box = (round(shape["x"]), round(shape["y"]), round(shape["x"]+shape["width"]), round(shape["y"]+shape["height"]))
            draw.rounded_rectangle(box, radius=max(0, round(shape.get("rx", 0))), fill=fill, outline=stroke, width=line_width)
        elif kind == "circle":
            r=shape["r"]; box=(shape["cx"]-r,shape["cy"]-r,shape["cx"]+r,shape["cy"]+r)
            draw.ellipse(tuple(round(v) for v in box),fill=fill,outline=stroke,width=line_width)
        elif kind == "ellipse":
            box=(shape["cx"]-shape["rx"],shape["cy"]-shape["ry"],shape["cx"]+shape["rx"],shape["cy"]+shape["ry"])
            draw.ellipse(tuple(round(v) for v in box),fill=fill,outline=stroke,width=line_width)
        elif kind == "line":
            draw.line((round(shape["x1"]),round(shape["y1"]),round(shape["x2"]),round(shape["y2"])),fill=stroke,width=line_width)
            r=line_width/2
            for px,py in ((shape["x1"],shape["y1"]),(shape["x2"],shape["y2"])):
                draw.ellipse((round(px-r),round(py-r),round(px+r),round(py+r)),fill=stroke)
    if layout != "symbol":
        font = _font(font_size)
        bbox = draw.textbbox((0,0), brand, font=font)
        text_h = bbox[3]-bbox[1]
        center_y = (height*scale)/2
        text_y = round(center_y - text_h/2 - bbox[1])
        max_width = (width - (text_x/scale) - 70) * scale
        text_width = draw.textlength(brand,font=font)
        if text_width > max_width:
            font = _font(max(24, int(font_size*max_width/text_width)))
            bbox = draw.textbbox((0,0), brand, font=font); text_h=bbox[3]-bbox[1]
            text_y=round(center_y-text_h/2-bbox[1])
        draw.text((text_x,text_y),brand,font=font,fill=_rgb(variant["ink"]))
    image = image.resize((width,height),Image.Resampling.LANCZOS)
    from io import BytesIO
    buf=BytesIO();image.save(buf,format="PNG",optimize=True)
    return buf.getvalue(),width,height


def _load_manifest(root: Path, args: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    supplied = str(args.get("manifest_path") or MANIFEST)
    if supplied != MANIFEST:
        raise ValueError("manifest_path must refer to the generated logo bundle")
    path = _inside(root, MANIFEST)
    if not path.is_file() or path.is_symlink():
        raise ValueError("logo bundle manifest has not been generated")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise ValueError("unsupported logo bundle manifest version")
    return path, manifest


def generate_svg(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    brand = _brand(args)
    variants=[]; files=[]
    for template in VARIANTS:
        variant=dict(template)
        variants.append(variant)
        for layout in LAYOUTS:
            rel=f"{BASE}/{variant['id']}-{layout}.svg"
            data,width,height=_svg(brand,variant,layout)
            entry=_write(root,rel,data)
            files.append({"variant":variant["id"],"label":variant["label"],"layout":layout,"format":"svg","width":width,"height":height,**entry})
    manifest={"schema_version":1,"brand_name":brand,"variants":variants,"layouts":list(LAYOUTS),"files":files,"png_rendered":False}
    _write_json(root,MANIFEST,manifest)
    return {"ok":True,"manifest_path":MANIFEST,"brand_name":brand,"variant_count":len(variants),"layout_count":len(LAYOUTS),"svg_count":len(files),"files":files,"external_provider_calls":0,"cost_usd":0.0}


def render_png(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    manifest_path,manifest=_load_manifest(root,args)
    by_id={v["id"]:v for v in manifest.get("variants",[]) if isinstance(v,dict)}
    if len(by_id)!=3: raise ValueError("logo bundle must contain exactly three named variants")
    png_files=[]
    svg_entries=[f for f in manifest.get("files",[]) if f.get("format")=="svg"]
    if len(svg_entries)!=9: raise ValueError("generate all 9 SVG layouts before rendering previews")
    for entry in svg_entries:
        variant=by_id.get(entry.get("variant"));layout=entry.get("layout")
        if not variant or layout not in LAYOUTS: raise ValueError("invalid variant/layout in manifest")
        rel=str(entry["path"])
        source=_inside(root,rel)
        if not source.is_file() or source.is_symlink(): raise ValueError("SVG source missing or unsafe")
        # PNG is rendered from the same constrained geometry plan as the editable SVG.
        data,width,height=_png(manifest["brand_name"],variant,layout)
        png_rel=Path(rel).with_suffix(".png").as_posix()
        info=_write(root,png_rel,data)
        png_files.append({"variant":variant["id"],"label":variant["label"],"layout":layout,"format":"png","width":width,"height":height,**info})
    manifest["files"]=[f for f in manifest["files"] if f.get("format")!="png"]+png_files
    manifest["png_rendered"]=True
    _write_json(root,MANIFEST,manifest)
    return {"ok":True,"manifest_path":MANIFEST,"brand_name":manifest["brand_name"],"png_count":len(png_files),"files":png_files,"external_provider_calls":0,"cost_usd":0.0}


def _svg_check(root: Path, entry: dict[str, Any], brand: str) -> tuple[bool,str]:
    path=_inside(root,str(entry.get("path") or ""))
    if not path.is_file() or path.is_symlink() or path.stat().st_size>2_000_000: return False,"SVG missing, unsafe or oversized"
    raw=path.read_bytes()
    lowered=raw.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:return False,"SVG DTD/entity declaration rejected"
    if len(raw)!=int(entry.get("size") or -1) or hashlib.sha256(raw).hexdigest()!=str(entry.get("sha256") or ""):
        return False,"SVG manifest integrity mismatch"
    try: document=ET.fromstring(raw)
    except ET.ParseError as exc:return False,"SVG XML invalid: "+str(exc)[:150]
    if document.tag.split("}")[-1]!="svg":return False,"root element is not SVG"
    for element in document.iter():
        tag=element.tag.split("}")[-1]
        if tag not in ALLOWED_SVG_TAGS:return False,"active SVG element rejected: "+tag
        for key,value in element.attrib.items():
            attr=key.split("}")[-1].lower();v=str(value).lower()
            if attr.startswith("on") or attr in {"href","src"}:return False,"active SVG attribute rejected: "+attr
            if "javascript:" in v or "url(" in v or ("http://" in v and attr!="xmlns") or "https://" in v:return False,"external SVG reference rejected"
        if tag=="text" and "".join(element.itertext()).strip()!=brand:return False,"wordmark text differs from brand name"
    if entry.get("layout") in ("lockup","wordmark"):
        texts=["".join(n.itertext()).strip() for n in document.iter() if n.tag.split("}")[-1]=="text"]
        if brand not in texts:return False,"brand wordmark missing"
    return True,"SVG is well-formed and contains only local safe geometry/text"


def validate_bundle(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    _,manifest=_load_manifest(root,args)
    brand=str(manifest.get("brand_name") or "")
    variants=manifest.get("variants") or []; layouts=manifest.get("layouts") or []
    files=manifest.get("files") or []
    svgs=[f for f in files if f.get("format")=="svg"];pngs=[f for f in files if f.get("format")=="png"]
    svg_ok=png_ok=True;forbidden_ok=True;details=[]
    for f in svgs:
        ok,detail=_svg_check(root,f,brand);svg_ok=svg_ok and ok
        if not ok:forbidden_ok=False
        details.append({"path":f.get("path"),"passed":ok,"detail":detail})
    for f in pngs:
        try:
            p=_inside(root,str(f.get("path") or ""))
            if not p.is_file() or p.is_symlink() or p.stat().st_size>2_000_000:raise ValueError("PNG missing, unsafe or oversized")
            data=p.read_bytes()
            if len(data)!=int(f.get("size") or -1) or hashlib.sha256(data).hexdigest()!=str(f.get("sha256") or ""):
                raise ValueError("PNG manifest integrity mismatch")
            with Image.open(p) as im:
                im.verify()
            with Image.open(p) as im:
                if im.format!="PNG" or im.size!=(int(f.get("width") or 0),int(f.get("height") or 0)):raise ValueError("PNG format/dimensions mismatch")
        except Exception as exc:
            png_ok=False;details.append({"path":f.get("path"),"passed":False,"detail":str(exc)[:180]})
    palette_ok=True;palette_details=[]
    for v in variants:
        text_ratio=_contrast(str(v.get("ink") or ""),str(v.get("background") or ""))
        accent_ratio=_contrast(str(v.get("accent") or ""),str(v.get("background") or ""))
        ok=text_ratio>=4.5 and accent_ratio>=3.0
        palette_ok=palette_ok and ok
        palette_details.append({"variant":v.get("id"),"text_contrast":round(text_ratio,2),"accent_contrast":round(accent_ratio,2),"passed":ok})
    expected={"nexus","orbit","signal"}
    variant_ok=len(variants)==3 and {v.get("id") for v in variants}==expected
    layout_ok=set(layouts)==set(LAYOUTS) and len(layouts)==3
    svg_count_ok=len(svgs)==9;png_count_ok=len(pngs)==9
    brand_ok=2<=len(brand)<=BRAND_LIMIT and all((f.get("brand_name")==brand) for f in [manifest])
    checks=[
        {"name":"three distinct logo variants","passed":variant_ok},
        {"name":"lockup, symbol and wordmark layouts","passed":layout_ok},
        {"name":"nine editable SVG assets","passed":svg_count_ok and svg_ok},
        {"name":"nine decoded PNG previews","passed":png_count_ok and png_ok},
        {"name":"exact brand wordmark","passed":brand_ok and svg_ok},
        {"name":"readability contrast","passed":palette_ok,"detail":palette_details},
        {"name":"no scripts, foreign objects or external references","passed":forbidden_ok},
    ]
    ok=all(c["passed"] for c in checks)
    return {"ok":ok,"manifest_path":MANIFEST,"brand_name":brand,"variant_count":len(variants),"layout_count":len(layouts),"svg_count":len(svgs),"png_count":len(pngs),"forbidden_content_passed":forbidden_ok,"checks":checks,"asset_details":details}


def package_bundle(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    _,manifest=_load_manifest(root,args)
    validation=validate_bundle(root,args)
    if not validation["ok"]:raise ValueError("refusing to package invalid logo bundle")
    entries=[f for f in manifest.get("files",[]) if f.get("format") in ("svg","png")]
    if len(entries)!=18:raise ValueError("logo bundle must contain all 18 SVG/PNG assets")
    total=sum(int(f.get("size") or 0) for f in entries)
    if total>MAX_BUNDLE_BYTES or len(entries)+2>MAX_FILES:raise ValueError("logo bundle exceeds archive quota")
    relative="artifacts/Fabra-Test-Logo-kit.zip";archive=_inside(root,relative);archive.parent.mkdir(parents=True,exist_ok=True)
    readme=("Fabra Test Logo — three original geometric concepts.\n"
            "Includes lockup, symbol-only and wordmark-only editable SVGs, plus PNG previews.\n"
            "The SVGs use live text and local geometry only; font appearance depends on the viewer's installed sans-serif font.\n")
    with zipfile.ZipFile(archive,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=8) as z:
        z.writestr("README.txt",readme)
        z.writestr("manifest.json",json.dumps(manifest,ensure_ascii=False,indent=2)+"\n")
        for f in entries:
            p=_inside(root,str(f["path"]))
            if not p.is_file() or p.is_symlink():raise ValueError("archive asset missing or unsafe")
            z.write(p,Path(f["path"]).name)
    size=archive.stat().st_size
    if size>MAX_BUNDLE_BYTES:archive.unlink(missing_ok=True);raise ValueError("compressed bundle exceeds archive limit")
    return {"ok":True,"path":relative,"size":size,"sha256":hashlib.sha256(archive.read_bytes()).hexdigest(),"files":len(entries)+2,"asset_count":len(entries),"external_provider_calls":0,"cost_usd":0.0,"cost_basis":"local Pillow renderer; no external provider"}


def execute(root: Path, name: str, args: dict[str, Any], meter: dict[str, Any]) -> dict[str, Any]:
    if name not in TOOL_NAMES:raise ValueError("unsupported logo tool")
    args=args if isinstance(args,dict) else {}
    root=Path(root).resolve()
    if name=="logo.svg.generate":return generate_svg(root,args)
    if name=="logo.png.render":return render_png(root,args)
    if name=="logo.bundle.validate":return validate_bundle(root,args)
    if name=="logo.bundle.zip":return package_bundle(root,args)
    raise ValueError("unsupported logo tool")
