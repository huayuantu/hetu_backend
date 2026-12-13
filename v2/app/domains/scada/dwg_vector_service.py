"""LibreDWG -> 紧凑矢量 JSON 转换服务（纯无状态解析，结果交由前端 Agent 处理）。

依赖系统已安装 LibreDWG 命令行工具 `dwgread`（支持 `dwgread -O JSON <file.dwg>`）。
同时兼容 LibreDWG 0.12+/0.13+ 的 `OBJECTS` 句柄引用图格式与扁平 `entities` 格式。
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from typing import Any

INST_TAG_RE = re.compile(
    r"^(DO|ORP|pH|PH|MLSS|CL|FT|LT|PT|TT|TI|LI|PI|AT|COD|NH3|SS|FM|LCV|FCV)([-_ ]?[0-9A-Za-z]+)?$",
    re.IGNORECASE,
)

POOL_KEYWORDS = (
    "池",
    "罐",
    "塔",
    "槽",
    "站",
    "房",
    "泵",
    "格栅",
    "UASB",
    "A/O",
    "AO",
    "MBR",
    "调节",
    "沉淀",
    "缺氧",
    "好氧",
    "厌氧",
    "污泥",
    "集水",
)


def clean_cad_text(raw: Any) -> str:
    if not raw:
        return ""
    text = str(raw)
    text = re.sub(r"\\[fFwWhHqQaAcCtToOlL][^;]*;", "", text)
    text = text.replace("\\P", "\n").replace("\\~", " ")
    text = text.replace("{", "").replace("}", "")
    text = re.sub(r"%%[pP]", "±", text)
    text = re.sub(r"%%[cC]", "Ø", text)
    text = re.sub(r"%%[dD]", "°", text)
    text = text.replace("%%%", "%")
    return text.strip()


def classify_layer(layer: str) -> str:
    name = (layer or "0").strip()
    lower = name.lower()
    if any(k in name for k in ("管道", "管线", "排水", "给水", "污水", "污泥", "曝气")) or "pipe" in lower:
        return "pipe"
    if any(k in name for k in ("设备", "仪表", "水泵", "风机")) or name in ("PUB_STRM",) or "equip" in lower:
        return "equip"
    if name in (
        "图框",
        "PUB_TAB",
        "TWT_TITLE",
        "center",
        "CEN",
        "cnter",
        "中心线",
        "DOTE",
        "DIM_ELEV",
        "PUB_DIM",
        "_标注",
    ) or any(k in lower for k in ("dim", "frame", "title", "axis", "center")):
        return "frame"
    return "base"


def classify_text(txt: str, layer: str) -> str:
    name = (layer or "").strip()
    if name in ("图框", "PUB_TAB", "TWT_TITLE"):
        return "frame"
    first_line = txt.split("\n")[0].strip()
    if INST_TAG_RE.match(first_line):
        return "inst"
    if any(k in txt for k in POOL_KEYWORDS):
        return "pool"
    return "text"


def _handle_id(val: Any) -> int | None:
    if isinstance(val, list) and len(val) >= 3:
        raw = val[-1]
        return int(raw) if isinstance(raw, (int, float)) else None
    if isinstance(val, int):
        return val
    return None


def _resolve_layer_name(
    raw_layer: Any, layer_by_handle: dict[int, str], parent_layer: str
) -> str:
    if isinstance(raw_layer, str) and raw_layer.strip():
        return raw_layer.strip()
    hid = _handle_id(raw_layer)
    if hid is not None and hid in layer_by_handle:
        name = layer_by_handle[hid]
        if name and name != "0":
            return name
    return parent_layer or "0"


def _transform_pt(
    x: float, y: float, tx: float, ty: float, sx: float, sy: float, rot: float
) -> tuple[float, float]:
    x1, y1 = x * sx, y * sy
    c, s = math.cos(rot), math.sin(rot)
    return (x1 * c - y1 * s + tx, x1 * s + y1 * c + ty)


def _extract_entities(
    entities: list[dict[str, Any]],
    blocks_by_name: dict[str, list[dict[str, Any]]],
    blocks_by_handle: dict[int, tuple[list[dict[str, Any]], tuple[float, float]]],
    layer_by_handle: dict[int, str],
    segs_by_layer: dict[str, list[tuple[float, float, float, float]]],
    texts: list[tuple[float, float, str, float, str, str]],
    *,
    tx: float = 0.0,
    ty: float = 0.0,
    sx: float = 1.0,
    sy: float = 1.0,
    rot: float = 0.0,
    depth: int = 0,
    parent_layer: str = "0",
) -> None:
    if depth > 6:
        return
    for ent in entities:
        etype = ent.get("entity") or ent.get("type") or ""
        if not etype:
            continue
        layer = _resolve_layer_name(ent.get("layer"), layer_by_handle, parent_layer)
        bucket = classify_layer(layer)

        if etype == "LINE":
            start = ent.get("start") or ent.get("start_pt")
            end = ent.get("end") or ent.get("end_pt")
            if start and end and len(start) >= 2 and len(end) >= 2:
                x1, y1 = _transform_pt(float(start[0]), float(start[1]), tx, ty, sx, sy, rot)
                x2, y2 = _transform_pt(float(end[0]), float(end[1]), tx, ty, sx, sy, rot)
                segs_by_layer[bucket].append((x1, y1, x2, y2))

        elif etype in ("LWPOLYLINE", "POLYLINE_2D"):
            pts = ent.get("points") or []
            if len(pts) >= 2:
                closed = bool(int(ent.get("flag", 0) or 0) & 1)
                tpts = [
                    _transform_pt(float(p[0]), float(p[1]), tx, ty, sx, sy, rot)
                    for p in pts
                    if isinstance(p, (list, tuple)) and len(p) >= 2
                ]
                for i in range(len(tpts) - 1):
                    segs_by_layer[bucket].append(
                        (tpts[i][0], tpts[i][1], tpts[i + 1][0], tpts[i + 1][1])
                    )
                if closed and len(tpts) > 2:
                    segs_by_layer[bucket].append(
                        (tpts[-1][0], tpts[-1][1], tpts[0][0], tpts[0][1])
                    )

        elif etype in ("CIRCLE", "ARC"):
            center = ent.get("center")
            r = ent.get("radius")
            if center and len(center) >= 2 and r and float(r) > 0:
                rf = float(r)
                a0 = float(ent.get("start_angle", 0.0)) if etype == "ARC" else 0.0
                a1 = float(ent.get("end_angle", math.tau)) if etype == "ARC" else math.tau
                if etype == "ARC" and a1 <= a0:
                    a1 += math.tau
                steps = 20 if etype == "CIRCLE" else max(6, int((a1 - a0) / (math.pi / 10)))
                prev: tuple[float, float] | None = None
                for i in range(steps + 1):
                    ang = a0 + (a1 - a0) * (i / steps)
                    px, py = _transform_pt(
                        float(center[0]) + rf * math.cos(ang),
                        float(center[1]) + rf * math.sin(ang),
                        tx,
                        ty,
                        sx,
                        sy,
                        rot,
                    )
                    if prev is not None:
                        segs_by_layer[bucket].append((prev[0], prev[1], px, py))
                    prev = (px, py)

        elif etype in ("TEXT", "MTEXT", "ATTRIB"):
            raw = ent.get("text_value") or ent.get("text") or ""
            txt = clean_cad_text(raw)
            pt = ent.get("ins_pt") or ent.get("insertion_pt") or ent.get("alignment_pt")
            if txt and pt and len(pt) >= 2:
                px, py = _transform_pt(float(pt[0]), float(pt[1]), tx, ty, sx, sy, rot)
                height = float(ent.get("height") or ent.get("text_height") or 200.0)
                kind = classify_text(txt, layer)
                texts.append((px, py, txt, height, layer, kind))

        elif etype == "INSERT":
            child_ents: list[dict[str, Any]] = []
            bx, by = 0.0, 0.0
            bh_id = _handle_id(ent.get("block_header"))
            if bh_id is not None and bh_id in blocks_by_handle:
                child_ents, (bx, by) = blocks_by_handle[bh_id]
            else:
                bname = ent.get("block_name") or ent.get("name")
                if isinstance(bname, str) and bname in blocks_by_name:
                    child_ents = blocks_by_name[bname]
            if not child_ents:
                continue
            ins = ent.get("ins_pt") or [0.0, 0.0]
            scale = ent.get("scale") or [1.0, 1.0]
            ang = float(ent.get("rotation") or ent.get("rotation_angle") or 0.0)
            scx = float(scale[0]) if len(scale) > 0 else 1.0
            scy = float(scale[1]) if len(scale) > 1 else 1.0
            nx, ny = _transform_pt(
                float(ins[0]) - bx * scx, float(ins[1]) - by * scy, tx, ty, sx, sy, rot
            )
            _extract_entities(
                child_ents,
                blocks_by_name,
                blocks_by_handle,
                layer_by_handle,
                segs_by_layer,
                texts,
                tx=nx,
                ty=ny,
                sx=sx * scx,
                sy=sy * scy,
                rot=rot + ang,
                depth=depth + 1,
                parent_layer=layer,
            )


def _extract_model_and_blocks(
    db: dict[str, Any],
) -> tuple[
    list[dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    dict[int, tuple[list[dict[str, Any]], tuple[float, float]]],
    dict[int, str],
]:
    """从 LibreDWG `OBJECTS` 或扁平格式中提取模型空间实体、块表与图层表。"""
    objects = db.get("OBJECTS")
    if isinstance(objects, list) and objects:
        obj_by_handle: dict[int, dict[str, Any]] = {}
        layer_by_handle: dict[int, str] = {}
        block_headers: list[dict[str, Any]] = []

        for obj in objects:
            if not isinstance(obj, dict):
                continue
            hid = _handle_id(obj.get("handle"))
            if hid is not None:
                obj_by_handle[hid] = obj
            otype = obj.get("object")
            if otype == "LAYER" and hid is not None:
                layer_by_handle[hid] = str(obj.get("name") or "0")
            elif otype == "BLOCK_HEADER":
                block_headers.append(obj)

        blocks_by_name: dict[str, list[dict[str, Any]]] = {}
        blocks_by_handle: dict[int, tuple[list[dict[str, Any]], tuple[float, float]]] = {}
        model_ents: list[dict[str, Any]] = []

        for bh in block_headers:
            bname = str(bh.get("name") or "")
            ent_refs = bh.get("entities") or []
            resolved_ents: list[dict[str, Any]] = []
            for ref in ent_refs:
                eh = _handle_id(ref)
                if eh is not None and eh in obj_by_handle:
                    resolved_ents.append(obj_by_handle[eh])
            base_pt = bh.get("base_pt") or [0.0, 0.0]
            bp = (float(base_pt[0]), float(base_pt[1])) if len(base_pt) >= 2 else (0.0, 0.0)
            bh_id = _handle_id(bh.get("handle"))
            if bname:
                blocks_by_name[bname] = resolved_ents
            if bh_id is not None:
                blocks_by_handle[bh_id] = (resolved_ents, bp)
            if bname.lower() == "*model_space":
                model_ents = resolved_ents

        if not model_ents:
            # 兜底：若找不到 *Model_Space，取所有 entmode==2 的模型空间图元
            model_ents = [
                o for o in objects if isinstance(o, dict) and o.get("entity") and o.get("entmode") == 2
            ]
        return model_ents, blocks_by_name, blocks_by_handle, layer_by_handle

    # 兼容旧扁平 JSON 格式
    blocks_by_name = {}
    for br in db.get("tables", {}).get("BLOCK_RECORD", {}).get("entries", []):
        name = br.get("name")
        if name:
            blocks_by_name[name] = br.get("entities") or []
    model_ents = db.get("entities") or db.get("model_space") or []
    return model_ents, blocks_by_name, {}, {}


def convert_dwg_json_to_compact_vector(
    db: dict[str, Any], filename: str = "drawing.dwg", target_w: int = 10700
) -> dict[str, Any]:
    """将 LibreDWG JSON 转换为前端离屏 Canvas 渲染器所需的紧凑整数矢量格式。"""
    model_ents, blocks_by_name, blocks_by_handle, layer_by_handle = _extract_model_and_blocks(db)
    segs_by_layer: dict[str, list[tuple[float, float, float, float]]] = {
        "base": [],
        "equip": [],
        "pipe": [],
        "frame": [],
    }
    raw_texts: list[tuple[float, float, str, float, str, str]] = []
    _extract_entities(
        model_ents,
        blocks_by_name,
        blocks_by_handle,
        layer_by_handle,
        segs_by_layer,
        raw_texts,
    )

    xs: list[float] = []
    ys: list[float] = []
    for k in ("base", "equip", "pipe"):
        for x1, y1, x2, y2 in segs_by_layer[k]:
            xs.extend((x1, x2))
            ys.extend((y1, y2))
    if not xs:
        for x1, y1, x2, y2 in segs_by_layer["frame"]:
            xs.extend((x1, x2))
            ys.extend((y1, y2))
    if not xs:
        return {
            "meta": {"name": filename, "w": target_w, "h": 8000, "unit": "norm"},
            "layers": {k: [] for k in segs_by_layer},
            "texts": [],
        }

    # 用 1%~99% 分位数排除 CAD 离群飞点（避免远处垃圾实体把主体压扁）
    xs_sorted = sorted(xs)
    ys_sorted = sorted(ys)
    n_pts = len(xs_sorted)
    lo_idx = int(n_pts * 0.01)
    hi_idx = max(lo_idx + 1, int(n_pts * 0.99) - 1)
    raw_min_x, raw_max_x = xs_sorted[lo_idx], xs_sorted[hi_idx]
    raw_min_y, raw_max_y = ys_sorted[lo_idx], ys_sorted[hi_idx]
    pad_x = max(1.0, (raw_max_x - raw_min_x) * 0.03)
    pad_y = max(1.0, (raw_max_y - raw_min_y) * 0.03)
    min_x, max_x = raw_min_x - pad_x, raw_max_x + pad_x
    min_y, max_y = raw_min_y - pad_y, raw_max_y + pad_y
    span_x = max(1e-3, max_x - min_x)
    span_y = max(1e-3, max_y - min_y)
    scale = target_w / span_x
    target_h = max(1000, min(20000, int(round(span_y * scale))))

    def norm_pt(x: float, y: float) -> tuple[int, int]:
        nx = int(round((x - min_x) * scale))
        ny = int(round((max_y - y) * scale))
        return nx, ny

    compact_layers: dict[str, list[int]] = {}
    for k, segs in segs_by_layer.items():
        flat: list[int] = []
        for x1, y1, x2, y2 in segs:
            nx1, ny1 = norm_pt(x1, y1)
            nx2, ny2 = norm_pt(x2, y2)
            if nx1 == nx2 and ny1 == ny2:
                continue
            if (
                max(nx1, nx2) < -500
                or min(nx1, nx2) > target_w + 500
                or max(ny1, ny2) < -500
                or min(ny1, ny2) > target_h + 500
            ):
                continue
            flat.extend((nx1, ny1, nx2, ny2))
        compact_layers[k] = flat

    compact_texts: list[list[Any]] = []
    seen: set[tuple[int, int, str]] = set()
    for px, py, txt, height, layer, kind in raw_texts:
        nx, ny = norm_pt(px, py)
        if nx < -500 or nx > target_w + 500 or ny < -500 or ny > target_h + 500:
            continue
        key = (nx // 10, ny // 10, txt)
        if key in seen:
            continue
        seen.add(key)
        compact_texts.append([nx, ny, txt, max(8, int(round(height * scale))), layer, kind])

    return {
        "meta": {"name": filename, "w": target_w, "h": target_h, "unit": "norm"},
        "layers": compact_layers,
        "texts": compact_texts,
    }


def parse_dwg_bytes_to_compact_vector(
    raw_bytes: bytes, filename: str = "drawing.dwg", dwgread_bin: str = "dwgread"
) -> dict[str, Any]:
    """将上传的 .dwg 二进制内容解析为紧凑矢量 JSON。"""
    with tempfile.NamedTemporaryFile(suffix=".dwg", delete=False) as dwg_tf:
        dwg_tf.write(raw_bytes)
        tmp_dwg = dwg_tf.name
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as json_tf:
        tmp_json = json_tf.name
    try:
        try:
            proc = subprocess.run(
                [dwgread_bin, "-O", "JSON", "-o", tmp_json, tmp_dwg],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "服务端未安装 LibreDWG (`dwgread`)，无法直接解析 .dwg 文件，请改传 .dxf 或在服务器安装 libredwg-tools"
            ) from exc
        if proc.returncode != 0 or not os.path.exists(tmp_json):
            raise RuntimeError(f"dwgread 解析失败: {proc.stderr.strip() or 'unknown error'}")
        with open(tmp_json, encoding="utf-8", errors="ignore") as f:
            db = json.load(f)
        return convert_dwg_json_to_compact_vector(db, filename=filename)
    finally:
        if os.path.exists(tmp_dwg):
            os.remove(tmp_dwg)
        if os.path.exists(tmp_json):
            os.remove(tmp_json)
