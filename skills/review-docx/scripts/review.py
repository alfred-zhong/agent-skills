#!/usr/bin/env python3
"""review-docx helper.

Subcommands:
  init      create review workspace + review.docx copy, extract source.json
  render    print one block from blocks.json + source.json as markdown
  annotate  write one Word comment into review.docx via officecli and record it
  set       update block status (passed / skipped / done)
  status    print progress summary
  finish    validate review.docx with officecli and print summary

Docx mutations (comment insertion, run splitting, validation, comment queries)
go through the officecli CLI. lxml is used to inspect the source document and
to build the XML fragment used when a comment anchor needs a run split.
"""
import argparse
import base64
import copy
import getpass
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from lxml import etree

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def w(tag):
    return f"{{{W}}}{tag}"


def w14(tag):
    return f"{{{W14}}}{tag}"


def require_officecli():
    if shutil.which("officecli") is None:
        sys.exit(
            "找不到 officecli（需要用它读写 docx、写批注和校验）；"
            "安装见 officecli 技能：curl -fsSL https://d.officecli.ai/install.sh | bash"
        )


def oc(file, *args):
    cmd = ["officecli", args[0], str(file)]
    cmd.extend(args[1:])
    return subprocess.run(cmd, capture_output=True, text=True)


def oc_json(file, *args):
    p = oc(file, *args, "--json")
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        sys.exit(f"officecli 输出无法解析: {p.stdout[:500]}{p.stderr[:500]}")
    return p, data


def close_file(file):
    subprocess.run(["officecli", "close", str(file)], capture_output=True, text=True)


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# ---------------------------------------------------------------- source reader


def read_part(reader, name):
    try:
        return reader(name)
    except KeyError:
        return None


def parse_xml(data):
    if data is None:
        return None
    return etree.fromstring(data)


def para_id(p):
    v = p.get(w14("paraId"))
    return v.upper() if v else None


def parse_styles(read):
    root = parse_xml(read_part(read, "word/styles.xml"))
    if root is None:
        return {}
    styles = {}
    for st in root.iter(w("style")):
        sid = st.get(w("styleId"))
        name_el = st.find(w("name"))
        name = name_el.get(w("val")) if name_el is not None else (sid or "")
        outline = None
        ppr = st.find(w("pPr"))
        if ppr is not None:
            ol = ppr.find(w("outlineLvl"))
            if ol is not None and (ol.get(w("val")) or "9").isdigit():
                outline = int(ol.get(w("val")))
        styles[sid] = {"name": name, "outline": outline}
    return styles


def heading_level(p, styles):
    ppr = p.find(w("pPr"))
    sid = None
    outline = None
    if ppr is not None:
        ps = ppr.find(w("pStyle"))
        if ps is not None:
            sid = ps.get(w("val"))
        ol = ppr.find(w("outlineLvl"))
        if ol is not None and (ol.get(w("val")) or "9").isdigit():
            outline = int(ol.get(w("val")))
    if outline is None and sid in styles:
        outline = styles[sid]["outline"]
    name = (styles.get(sid) or {}).get("name", "") or (sid or "")
    m = re.match(r"(?i)^(?:heading|标题)\s*(\d+)$", name.strip())
    if m:
        return int(m.group(1))
    if sid:
        m = re.match(r"(?i)^heading(\d+)$", sid)
        if m:
            return int(m.group(1))
    if outline is not None and outline < 9:
        return outline + 1
    return None


def drawing_alt(el):
    for ch in el.iter():
        local = ch.tag.rsplit("}", 1)[-1]
        if local in ("docPr", "cNvPr"):
            for attr in ("descr", "title"):
                val = (ch.get(attr) or "").strip()
                if val:
                    return val
            break
    for ch in el.iter():
        local = ch.tag.rsplit("}", 1)[-1]
        if local in ("shape", "imagedata"):
            val = (ch.get("alt") or "").strip()
            if val:
                return val
    return ""


def media_ref(el):
    rid = None
    for ch in el.iter():
        local = ch.tag.rsplit("}", 1)[-1]
        if local == "blip":
            rid = ch.get(f"{{{R}}}embed")
        elif local == "imagedata":
            rid = ch.get(f"{{{R}}}id")
        if rid:
            break
    return rid, drawing_alt(el)


def list_level(p):
    ppr = p.find(w("pPr"))
    if ppr is None:
        return None
    numpr = ppr.find(w("numPr"))
    if numpr is None:
        return None
    ilvl = numpr.find(w("ilvl"))
    if ilvl is not None and (ilvl.get(w("val")) or "0").isdigit():
        return int(ilvl.get(w("val")))
    return 0


def para_text(p):
    parts = []
    images = 0
    footnote_ids = []
    media = []

    def walk(el):
        nonlocal images
        for ch in el:
            t = ch.tag
            if t == w("t"):
                parts.append(ch.text or "")
            elif t == w("tab"):
                parts.append("\t")
            elif t in (w("br"), w("cr")):
                parts.append("\n")
            elif t == f"{{{MC}}}AlternateContent":
                branch = None
                for cand in ch:
                    if cand.tag == f"{{{MC}}}Choice":
                        branch = cand
                        break
                if branch is None:
                    branch = ch.find(f"{{{MC}}}Fallback")
                if branch is not None:
                    walk(branch)
            elif t in (w("drawing"), w("pict")):
                images += 1
                rid, alt = media_ref(ch)
                media.append({"rId": rid, "alt": alt})
                parts.append(f"[图片：{alt}]" if alt else "[图片]")
            elif t == w("footnoteReference"):
                fid = ch.get(w("id")) or ""
                footnote_ids.append(fid)
                parts.append(f"[脚注 {fid}]")
            elif t in (
                w("instrText"),
                w("delText"),
                w("del"),
                w("moveFrom"),
                w("pPr"),
                w("rPr"),
                w("commentReference"),
                w("commentRangeStart"),
                w("commentRangeEnd"),
                w("bookmarkStart"),
                w("bookmarkEnd"),
            ):
                continue
            else:
                walk(ch)

    walk(p)
    return "".join(parts), images, footnote_ids, media


def parse_notes(read, part, tag):
    root = parse_xml(read_part(read, "word/" + part))
    if root is None:
        return {}
    out = {}
    for el in root.iter(w(tag)):
        kind = el.get(w("type")) or ""
        if "separator" in kind or "continuation" in kind:
            continue
        nid = el.get(w("id"))
        text = "".join(t.text or "" for t in el.iter(w("t"))).strip()
        if text:
            out[nid] = text
    return out


def parse_comments(read):
    root = parse_xml(read_part(read, "word/comments.xml"))
    if root is None:
        return {}
    out = {}
    for c in root.iter(w("comment")):
        cid = c.get(w("id"))
        text = "".join(t.text or "" for t in c.iter(w("t"))).strip()
        out[cid] = {
            "author": c.get(w("author")) or "",
            "date": c.get(w("date")) or "",
            "text": text,
        }
    return out


def para_comments(p, comments_map):
    ids = []
    for el in p.iter():
        if el.tag in (w("commentRangeStart"), w("commentReference")):
            cid = el.get(w("id"))
            if cid in comments_map and cid not in ids:
                ids.append(cid)
    return [
        {"author": comments_map[c]["author"], "text": comments_map[c]["text"]}
        for c in ids
        if comments_map[c]["text"]
    ]


def is_toc_sdt(sdt):
    gallery = sdt.find(f".//{w('docPartGallery')}")
    if gallery is None:
        return False
    val = (gallery.get(w("val")) or "").lower()
    return "content" in val or "目录" in val


def iter_block_children(container):
    for ch in container:
        if ch.tag == w("sdt"):
            if is_toc_sdt(ch):
                continue
            content = ch.find(w("sdtContent"))
            if content is not None:
                yield from iter_block_children(content)
        elif ch.tag in (w("p"), w("tbl")):
            yield ch


def md_escape_cell(text):
    return text.strip().replace("|", "\\|").replace("\n", "<br>")


def extract_source(read, doc_path, review_docx):
    doc_root = parse_xml(read_part(read, "word/document.xml"))
    if doc_root is None:
        sys.exit("review.docx 里缺少 word/document.xml")
    body = doc_root.find(w("body"))
    styles = parse_styles(read)
    comments_map = parse_comments(read)
    footnotes_map = parse_notes(read, "footnotes.xml", "footnote")
    units = []
    stack = []

    def add_paragraph(p):
        text, images, fns, media = para_text(p)
        existing = para_comments(p, comments_map)
        if not text.strip() and images == 0 and not existing:
            return
        level = heading_level(p, styles)
        if level is not None:
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, text.strip()))
            section = [t for _, t in stack]
            kind = "heading"
        else:
            level = None
            section = [t for _, t in stack]
            kind = "paragraph"
        notes = [
            {"id": fid, "text": footnotes_map[fid]}
            for fid in fns
            if fid in footnotes_map
        ]
        units.append(
            {
                "n": len(units),
                "paraId": para_id(p),
                "kind": kind,
                "level": level,
                "list_level": None if kind == "heading" else list_level(p),
                "text": text,
                "section": section,
                "images": images,
                "media": media,
                "footnotes": notes,
                "existing_comments": existing,
            }
        )

    def add_table(tbl):
        rows = []
        img_total = 0
        media_total = []
        for tr in tbl.findall(w("tr")):
            row = []
            for tc in tr.findall(w("tc")):
                paras = []
                for p in tc.findall(w("p")):
                    text, imgs, _, media = para_text(p)
                    img_total += imgs
                    media_total.extend(media)
                    paras.append(
                        {
                            "text": text,
                            "paraId": para_id(p),
                        }
                    )
                row.append(
                    {
                        "text": "\n".join(x["text"] for x in paras if x["text"].strip()),
                        "paragraphs": paras,
                    }
                )
            rows.append(row)
        if not rows:
            return
        width = max(len(r) for r in rows)
        md_lines = []
        for i, row in enumerate(rows):
            cells = [md_escape_cell(c["text"]) for c in row]
            cells += [""] * (width - len(cells))
            md_lines.append("| " + " | ".join(cells) + " |")
            if i == 0:
                md_lines.append("|" + "---|" * width)
        units.append(
            {
                "n": len(units),
                "paraId": None,
                "kind": "table",
                "level": None,
                "list_level": None,
                "text": "\n".join(md_lines),
                "section": [t for _, t in stack],
                "cells": rows,
                "images": img_total,
                "media": media_total,
                "footnotes": [],
                "existing_comments": [],
            }
        )

    for ch in iter_block_children(body):
        if ch.tag == w("p"):
            add_paragraph(ch)
        else:
            add_table(ch)
    return {
        "doc": str(doc_path),
        "review_docx": str(review_docx),
        "generated_at": now(),
        "units": units,
    }


DISPLAY_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".avif"}
CONVERT_EXTS = {".emf", ".wmf", ".tif", ".tiff"}


def image_rels(read):
    root = parse_xml(read_part(read, "word/_rels/document.xml.rels"))
    out = {}
    if root is None:
        return out
    for rel in root:
        if (rel.get("Type") or "").endswith("/image") and rel.get("Target"):
            if (rel.get("TargetMode") or "").lower() == "external":
                continue
            out[rel.get("Id")] = rel.get("Target")
    return out


def media_zip_path(target):
    t = target.replace("\\", "/")
    if t.startswith("/"):
        return posixpath.normpath(t.lstrip("/"))
    return posixpath.normpath(posixpath.join("word", t))


def html_body_images(docx_file):
    from lxml import html as lxml_html

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "view.html"
        p = oc(docx_file, "view", "html", "-o", str(out))
        if p.returncode != 0 or not out.is_file():
            msg = (p.stderr or p.stdout or "").strip().splitlines()
            return [], f"officecli view html 失败：{msg[0] if msg else '未知错误'}"
        doc = lxml_html.fromstring(out.read_text(encoding="utf-8"))
    imgs = []
    for img in doc.xpath("//img"):
        src = img.get("src") or ""
        m = re.match(r"data:image/([A-Za-z0-9+.-]+);base64,(.*)", src, re.S)
        if not m:
            continue
        path = None
        anc = img
        while anc is not None:
            path = anc.get("data-path")
            if path:
                break
            anc = anc.getparent()
        if not (path or "").startswith("/body"):
            continue
        ext = m.group(1).lower()
        ext = {"jpeg": "jpg", "svg+xml": "svg", "x-emf": "emf", "x-wmf": "wmf"}.get(
            ext, ext
        )
        try:
            data = base64.b64decode(m.group(2))
        except Exception:
            continue
        imgs.append({"ext": ext, "data": data})
    return imgs, None


def materialize_images(read, review_dir, source, review_docx):
    targets = image_rels(read)
    image_dir = review_dir / "images"
    warnings = []
    resolved = {}
    all_media = [m for u in source["units"] for m in u.get("media", [])]
    pending = []

    for m in all_media:
        rid = m.get("rId")
        if not rid or rid in resolved:
            continue
        target = targets.get(rid)
        if not target:
            resolved[rid] = None
            continue
        ext = Path(target).suffix.lower()
        if ext in CONVERT_EXTS:
            pending.append(m)
            continue
        zpath = media_zip_path(target)
        try:
            data = read(zpath)
        except KeyError:
            warnings.append(f"{zpath} 不在文档包内")
            resolved[rid] = None
            continue
        name = posixpath.basename(zpath)
        if ext in DISPLAY_EXTS:
            image_dir.mkdir(parents=True, exist_ok=True)
            out = image_dir / name
            if not out.exists():
                out.write_bytes(data)
            resolved[rid] = f"images/{name}"
        else:
            warnings.append(f"{name} 格式（{ext}）无法直接显示")

    if pending:
        if shutil.which("officecli") is None:
            warnings.append("矢量图（EMF/WMF）需要 render，未找到 officecli")
        else:
            body_imgs, err = html_body_images(review_docx)
            if err:
                warnings.append(err)
            elif len(body_imgs) != len(all_media):
                warnings.append(
                    f"officecli 渲染图数（{len(body_imgs)}）与文档图片数（{len(all_media)}）不一致，跳过矢量图转换"
                )
            else:
                for m, img in zip(all_media, body_imgs):
                    rid = m.get("rId")
                    if not rid or rid in resolved:
                        continue
                    zpath = media_zip_path(targets.get(rid) or "")
                    image_dir.mkdir(parents=True, exist_ok=True)
                    out = image_dir / f"{Path(zpath).stem}.{img['ext']}"
                    if not out.exists():
                        out.write_bytes(img["data"])
                    resolved[rid] = f"images/{out.name}"

    for m in all_media:
        rel = resolved.get(m.get("rId"))
        if rel:
            m["path"] = rel
    return warnings


# ---------------------------------------------------------------- officecli helpers


def paragraph_path_map(file):
    _, data = oc_json(file, "query", "paragraph")
    out = {}
    for r in data.get("data", {}).get("results", []):
        fmt = r.get("format") or {}
        pid = (fmt.get("paraId") or "").upper()
        if pid:
            out[pid] = r.get("path")
    return out


def get_paragraph(file, path):
    p, data = oc_json(file, "get", path, "--depth", "2")
    results = data.get("data", {}).get("results", [])
    if not results:
        sys.exit(f"officecli 找不到段落: {path}")
    return results[0]


def ensure_paraids_via_officecli(file):
    """Make officecli persist w14:paraId on every paragraph of review.docx.

    officecli assigns paraIds on save; setting mc:Ignorable to its existing
    value is a harmless write that triggers that assignment.
    """
    if shutil.which("officecli") is None:
        sys.exit("找不到 officecli；review-docx 依赖它读写 docx")
    p, data = oc_json(file, "raw", "/document")
    raw = (data.get("data") or "").lstrip("\ufeff")
    root = etree.fromstring(raw.encode("utf-8"))
    missing = any(not p.get(w14("paraId")) for p in root.iter(w("p")))
    if not missing:
        return
    ignorable = root.get(
        "{http://schemas.openxmlformats.org/markup-compatibility/2006}Ignorable"
    )
    if ignorable is None:
        ignorable = "w14"
    res = oc(
        file,
        "raw-set",
        "/document",
        "--xpath",
        "//w:document",
        "--action",
        "setattr",
        "--xml",
        f"mc:Ignorable={ignorable}",
    )
    if res.returncode != 0:
        sys.exit(f"officecli 回填 paraId 失败: {(res.stdout + res.stderr).strip()}")
    close_file(file)


def run_text(run):
    return "".join(t.text or "" for t in run.findall(w("t")))


def make_text_run(src_run, text):
    nr = etree.Element(w("r"), nsmap={"w": W, "w14": W14})
    for k, v in src_run.attrib.items():
        nr.set(k, v)
    rpr = src_run.find(w("rPr"))
    if rpr is not None:
        nr.append(copy.deepcopy(rpr))
    t = etree.SubElement(nr, w("t"))
    t.text = text
    if text != text.strip(" \t\n\r"):
        t.set(XML_SPACE, "preserve")
    return nr


def split_run(file, para_id_value, runs, run_idx, prefix, mid, suffix):
    """Split one text run into prefix/mid/suffix runs via officecli raw-set.

    Returns the expected index (0-based in officecli's run list) of the mid
    run, or None when the run cannot be split safely.
    """
    p, data = oc_json(file, "raw", "/document")
    raw = (data.get("data") or "").lstrip("\ufeff")
    root = etree.fromstring(raw.encode("utf-8"))
    para = None
    for cand in root.iter(w("p")):
        v = cand.get(w14("paraId"))
        if v and v.upper() == para_id_value.upper():
            para = cand
            break
    if para is None:
        return None
    direct = [ch for ch in para if ch.tag == w("r")]
    target_text = runs[run_idx].get("text", "")
    occurrence = sum(1 for r in runs[:run_idx] if r.get("text", "") == target_text)
    candidates = []
    for k, r in enumerate(direct):
        if r.find(w("commentReference")) is not None:
            continue
        if run_text(r) == target_text:
            candidates.append((k, r))
    if occurrence >= len(candidates):
        return None
    xpath_idx, run = candidates[occurrence]
    extra = [
        ch
        for ch in run
        if ch.tag not in (w("rPr"), w("t"), w("lastRenderedPageBreak"))
    ]
    if extra:
        return None
    parts = []
    for text in (prefix, mid, suffix):
        if text != "":
            parts.append(make_text_run(run, text))
    if not parts:
        return None
    xml = "".join(etree.tostring(el, encoding="unicode") for el in parts)
    xpath = f"//w:p[@w14:paraId='{para_id_value}']/w:r[{xpath_idx + 1}]"
    res = oc(
        file,
        "raw-set",
        "/document",
        "--xpath",
        xpath,
        "--action",
        "replace",
        "--xml",
        xml,
    )
    if res.returncode != 0:
        return None
    return run_idx + (1 if prefix else 0)


def find_anchor_run(file, para_path, para_id_value, runs, run_idx, anchor, prefix):
    para = get_paragraph(file, para_path)
    new_runs = [c for c in para.get("children", []) if c.get("type") == "run"]
    expected = run_idx + (1 if prefix else 0)
    if expected < len(new_runs) and new_runs[expected].get("text", "") == anchor:
        return new_runs[expected].get("path")
    hits = [r for r in new_runs if r.get("text", "") == anchor]
    if len(hits) == 1:
        return hits[0].get("path")
    return None


def write_comment(file, para_path, para_id_value, anchor, text, author, initials):
    """Add one comment via officecli.

    Anchors to the exact run containing the anchor when possible (splitting
    the run through officecli raw-set); falls back to paragraph-level anchor.
    Returns (rc, output, info).
    """
    para = get_paragraph(file, para_path)
    runs = [c for c in para.get("children", []) if c.get("type") == "run"]
    texts = [r.get("text", "") for r in runs]
    flat = "".join(texts)
    used_anchor = anchor
    note = ""
    target = para.get("path") or para_path

    if anchor in flat:
        i = flat.find(anchor)
        if flat.find(anchor, i + 1) >= 0:
            return (
                1,
                f"anchor matches multiple spots in block: {anchor!r} -- lengthen it with more context",
                {},
            )
        j = i + len(anchor)
        pos = 0
        start_idx = end_idx = None
        start_off = end_off = 0
        for idx, t in enumerate(texts):
            if start_idx is None and pos + len(t) > i:
                start_idx = idx
                start_off = i - pos
            if start_idx is not None and pos + len(t) >= j:
                end_idx = idx
                end_off = j - pos
                break
            pos += len(t)
        if start_idx is not None and start_idx == end_idx:
            t = texts[start_idx]
            if start_off == 0 and end_off == len(t):
                target = runs[start_idx].get("path") or target
            else:
                prefix, mid, suffix = t[:start_off], t[start_off:end_off], t[end_off:]
                new_idx = split_run(
                    file, para_id_value, runs, start_idx, prefix, mid, suffix
                )
                if new_idx is not None:
                    run_path = find_anchor_run(
                        file,
                        para_path,
                        para_id_value,
                        runs,
                        start_idx,
                        anchor,
                        prefix,
                    )
                    if run_path:
                        target = run_path
                    else:
                        note = "锚点已拆分但未能定位 run，回退到整段"
                else:
                    note = "锚点所在 run 无法拆分，回退到整段"
        else:
            note = "锚点跨多个 run，回退到整段"
    else:
        note = "锚点在 run 文本中未找到，回退到整段"

    res = subprocess.run(
        [
            "officecli",
            "add",
            str(file),
            target,
            "--type",
            "comment",
            "--prop",
            f"text={text}",
            "--prop",
            f"author={author}",
            "--prop",
            f"initials={initials}",
        ],
        capture_output=True,
        text=True,
    )
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0:
        return res.returncode, out, {"note": note}
    comment_path = None
    m = re.search(r"Added comment at (/comments/comment\[\d+\])", out)
    if m:
        comment_path = m.group(1)
    comment_id = ""
    if comment_path:
        _, data = oc_json(file, "get", comment_path)
        results = data.get("data", {}).get("results", [])
        if results:
            comment_id = str((results[0].get("format") or {}).get("id") or "")
    if not comment_id:
        _, data = oc_json(file, "query", "comment")
        results = data.get("data", {}).get("results", [])
        hits = [
            c
            for c in results
            if c.get("text") == text
            and ((c.get("format") or {}).get("author") or "") == author
        ]
        if hits:
            comment_id = str((hits[-1].get("format") or {}).get("id") or "")
    return 0, out, {
        "comment_id": comment_id,
        "anchor": used_anchor,
        "note": note,
        "target": target,
    }


# ---------------------------------------------------------------- commands


def resolve_review_dir(arg):
    p = Path(arg).expanduser().resolve()
    if p.is_dir():
        return p
    cand = Path.cwd() / arg
    if cand.is_dir():
        return cand.resolve()
    sys.exit(f"审阅目录不存在: {arg}")


def cmd_init(args):
    require_officecli()
    doc = Path(args.docx).expanduser().resolve()
    if not doc.is_file() or doc.suffix.lower() != ".docx":
        sys.exit(f"不是有效的 .docx 文件: {doc}")
    stem = doc.stem
    review_dir = (
        Path(args.review_dir).expanduser().resolve()
        if args.review_dir
        else doc.parent / f"review-{stem}"
    )
    review_docx = doc.parent / f"{stem}.review.docx"

    if review_dir.exists():
        if not args.restart:
            print(f"EXISTS {review_dir}")
            print(f"REVIEW_DOCX {review_docx}")
            print("已存在审阅目录：续审请直接读取，重新开始请加 --restart")
            return 0
        backup = review_dir.with_name(
            review_dir.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S")
        )
        review_dir.rename(backup)
        if review_docx.exists():
            shutil.move(str(review_docx), str(backup / review_docx.name))
            print(f"旧审阅副本已移入备份: {backup / review_docx.name}")
        print(f"旧审阅目录已备份: {backup}")

    review_dir.mkdir(parents=True)
    shutil.copy2(doc, review_docx)
    ensure_paraids_via_officecli(review_docx)
    paths = paragraph_path_map(review_docx)

    with zipfile.ZipFile(review_docx) as zf:
        source = extract_source(zf.read, doc, review_docx)
        image_warnings = materialize_images(zf.read, review_dir, source, review_docx)
    for u in source["units"]:
        pid = u.get("paraId")
        if pid:
            u["path"] = paths.get(pid.upper())
        for row in u.get("cells", []):
            for cell in row:
                for p in cell.get("paragraphs", []):
                    cpid = p.get("paraId")
                    if cpid:
                        p["path"] = paths.get(cpid.upper())
    close_file(review_docx)
    save_json(review_dir / "source.json", source)
    save_json(
        review_dir / "comments.json",
        {"doc": str(doc), "review_docx": str(review_docx), "comments": []},
    )
    save_json(
        review_dir / "state.json",
        {
            "doc": str(doc),
            "review_docx": str(review_docx),
            "phase": "analyzing",
            "created_at": now(),
            "updated_at": now(),
        },
    )

    units = source["units"]
    headings = [u for u in units if u["kind"] == "heading"]
    tables = [u for u in units if u["kind"] == "table"]
    media = [m for u in units for m in u.get("media", [])]
    print(f"REVIEW_DIR {review_dir}")
    print(f"REVIEW_DOCX {review_docx}")
    print(f"UNITS {len(units)} (headings={len(headings)}, tables={len(tables)})")
    print(f"IMAGES {sum(1 for m in media if m.get('path'))}/{len(media)}")
    for msg in image_warnings:
        print(f"WARN 图片：{msg}")
    print("OUTLINE")
    for u in headings:
        indent = "  " * max(0, (u["level"] or 1) - 1)
        print(f"{indent}- [{u['n']}] {u['text'].strip()}")
    return 0


def load_blocks(review_dir):
    path = review_dir / "blocks.json"
    if not path.is_file():
        sys.exit(f"缺少 {path}（先完成文档分析并写入 blocks.json）")
    return load_json(path)


def find_block(blocks, bid):
    for b in blocks.get("blocks", []):
        if b.get("id") == bid:
            return b
    sys.exit(f"blocks.json 里没有块 {bid}")


def load_context(args):
    review_dir = resolve_review_dir(args.review_dir)
    source = load_json(review_dir / "source.json")
    blocks = load_blocks(review_dir)
    units = {u["n"]: u for u in source["units"]}
    block = find_block(blocks, args.block)
    return review_dir, source, blocks, units, block


def update_state(review_dir, phase=None):
    state = load_json(review_dir / "state.json")
    if phase:
        state["phase"] = phase
    state["updated_at"] = now()
    save_json(review_dir / "state.json", state)


def unit_paragraphs(unit):
    if unit["kind"] == "table":
        out = []
        for row in unit.get("cells", []):
            for cell in row:
                for p in cell.get("paragraphs", []):
                    if p.get("paraId"):
                        out.append({"paraId": p["paraId"], "text": p["text"]})
        return out
    if unit.get("paraId"):
        return [{"paraId": unit["paraId"], "text": unit["text"]}]
    return []


IMAGE_PLACEHOLDER_RE = re.compile(r"\[图片(?:：[^\]]*)?\]")
IMAGE_ONLY_RE = re.compile(r"\s*(?:\[图片(?:：[^\]]*)?\]\s*)+")


def md_alt(text):
    return text.replace("[", "\\[").replace("]", "\\]")


def render_media_text(text, unit, review_dir):
    entries = iter(unit.get("media", []))

    def repl(m):
        entry = next(entries, None)
        if not entry or not entry.get("path"):
            return m.group(0)
        alt = entry.get("alt") or "图片"
        path = (review_dir / entry["path"]).resolve()
        return f"![{md_alt(alt)}](<{path}>)"

    return IMAGE_PLACEHOLDER_RE.sub(repl, text)


def cmd_render(args):
    review_dir, source, blocks, units, block = load_context(args)
    bid = block["id"]
    lines = [f"### {bid} · {block.get('title', '')}".rstrip(" ·"), ""]
    lines.append(f"原文位置：{block.get('source_location', '')}")
    lines.append("")
    for label, ref in enumerate(block.get("unit_refs", []), 1):
        unit = units.get(ref)
        if unit is None:
            lines.append(f"**[{label}]** （缺失单元 ref={ref}）")
            continue
        if unit["kind"] == "table":
            lines.append(f"**[{label}]** （表格）")
            lines.append("")
            lines.append(render_media_text(unit["text"], unit, review_dir))
        else:
            level = unit.get("list_level")
            prefix = "  " * level + "- " if level is not None else ""
            text = render_media_text(unit["text"], unit, review_dir)
            if unit.get("images") and IMAGE_ONLY_RE.fullmatch(unit["text"]):
                lines.append(f"**[{label}]**{(' ' + prefix.rstrip()) if prefix else ''}")
                lines.append("")
                lines.append(text.strip())
            else:
                lines.append(f"**[{label}]** {prefix}{text}")
        for fn in unit.get("footnotes", []):
            lines.append(f"（脚注 {fn['id']}：{fn['text']}）")
        for c in unit.get("existing_comments", []):
            lines.append(f"> 原文已有批注（{c['author'] or '匿名'}）：{c['text']}")
        lines.append("")
    dups = block.get("duplicate_refs", [])
    if dups:
        lines.append("**重复对照**")
        for d in dups:
            unit = units.get(d.get("ref"))
            snippet = ""
            where = ""
            if unit:
                snippet = unit["text"].replace("\n", " ")[:40]
                where = " > ".join(unit.get("section", []))
            note = d.get("note") or ""
            loc = f"（原文：{where}）" if where else ""
            lines.append(f"- [原 {d.get('ref')}] {snippet} → {note}{loc}")
            for c in (unit or {}).get("existing_comments", []):
                lines.append(f"> 原文已有批注（{c['author'] or '匿名'}）：{c['text']}")
        lines.append("")
    sugs = [s for s in blocks.get("suggestions", []) if s.get("block") == bid]
    if sugs:
        ref_to_label = {ref: i for i, ref in enumerate(block.get("unit_refs", []), 1)}
        lines.append("**💡 建议**")
        for s in sugs:
            status = s.get("status", "pending")
            suffix = "" if status == "pending" else f"（{status}）"
            label = ref_to_label.get(s.get("ref"))
            where = f"（第 {label} 段）" if label else ""
            lines.append(
                f"- {s['id']} [{s.get('category', '')}]{where}：{s.get('text', '')}{suffix}"
            )
        lines.append("")
    terms = block.get("terms", [])
    if terms:
        lines.append("**📖 术语**")
        for t in terms:
            src = f"（来源：{t['source']}）" if t.get("source") else ""
            lines.append(f"- **{t.get('term', '')}**：{t.get('explain', '')}{src}")
        lines.append("")
    print("\n".join(lines).rstrip())
    return 0


def cmd_annotate(args):
    require_officecli()
    review_dir, source, blocks, units, block = load_context(args)
    bid = block["id"]

    suggestion = None
    if args.suggestion:
        for s in blocks.get("suggestions", []):
            if s.get("id") == args.suggestion:
                suggestion = s
                break
        if suggestion is None:
            sys.exit(f"blocks.json 里没有建议 {args.suggestion}")
        if suggestion.get("block") != bid:
            sys.exit(f"建议 {args.suggestion} 属于块 {suggestion.get('block')}，不是 {bid}")
        if suggestion.get("status", "pending") == "adopted" and not args.dry_run:
            sys.exit(f"建议 {args.suggestion} 已经采纳过")
    text = args.text or (suggestion or {}).get("text")
    anchor = args.anchor or (suggestion or {}).get("anchor")
    if not text:
        sys.exit("缺少批注文案：传 --text，或 --suggestion 指向带 text 的建议")
    if not anchor:
        sys.exit("缺少原文锚点：传 --anchor，或 --suggestion 指向带 anchor 的建议")

    if args.para is not None and args.ref is not None:
        sys.exit("--para 与 --ref 二选一")
    if args.para is not None:
        if not 1 <= args.para <= len(block.get("unit_refs", [])):
            sys.exit(f"块 {bid} 只有 {len(block.get('unit_refs', []))} 段")
        ref = block["unit_refs"][args.para - 1]
    elif args.ref is not None:
        ref = args.ref
    else:
        sys.exit("需要 --para（块内段落序号）或 --ref（源单元编号 n）；表格也用 --para 指向表格段")
    unit = units.get(ref)
    if unit is None:
        sys.exit(f"源单元 ref={ref} 不存在")

    pid = None
    cell_path = None
    if args.para_id:
        pid = args.para_id.strip().lstrip("#").upper()
    elif args.cell:
        m = re.match(r"^(\d+),(\d+)$", args.cell)
        if not m:
            sys.exit("--cell 格式应为 行,列（从 1 开始）")
        r, c = int(m.group(1)) - 1, int(m.group(2)) - 1
        if unit["kind"] != "table":
            sys.exit("只有表格单元可以用 --cell")
        try:
            cell = unit["cells"][r][c]
        except IndexError:
            sys.exit(f"表格没有单元格 {args.cell}")
        paras = [p for p in cell.get("paragraphs", []) if p.get("paraId")]
        hit = [p for p in paras if anchor in p["text"]]
        pick = (hit or paras or [None])[0]
        if not pick:
            sys.exit(f"单元格 {args.cell} 里没有带 paraId 的段落")
        pid = pick["paraId"]
        cell_path = pick.get("path")
    else:
        pid = unit.get("paraId")
        if not pid:
            sys.exit("表格单元请用 --para 指向表格段并加 --cell 行,列（或 --para-id）指定批注落点")

    paras = unit_paragraphs(unit)
    candidates = [p["text"] for p in paras if p["paraId"] == pid] or [unit["text"]]
    if not any(anchor in t for t in candidates):
        sys.exit(
            f"锚点文字在段落 #{pid} 里找不到: {anchor!r}\n段落原文: {candidates[0][:200]!r}"
        )

    review_docx = Path(source["review_docx"])
    if not review_docx.is_file():
        sys.exit(f"审阅副本不存在: {review_docx}")
    author = args.author or os.environ.get("REVIEW_AUTHOR") or getpass.getuser()
    initials = args.initials or (author[:1].upper() if author else "R")

    paths = paragraph_path_map(review_docx)
    para_path = paths.get(pid.upper()) or cell_path
    if not para_path:
        sys.exit(f"officecli 找不到段落 paraId={pid} 对应的路径")

    target_file = review_docx
    backup = None
    if args.dry_run:
        tmp = Path(tempfile.mkdtemp(prefix="review-dry-"))
        target_file = tmp / review_docx.name
        shutil.copy2(review_docx, target_file)
    else:
        fd, backup_name = tempfile.mkstemp(prefix=".review-bak-", dir=review_docx.parent)
        os.close(fd)
        shutil.copy2(review_docx, backup_name)
        backup = Path(backup_name)

    rc, out, info = write_comment(
        target_file, para_path, pid, anchor, text, author, initials
    )
    used_anchor = info.get("anchor", anchor)
    if (
        rc != 0
        and "matches multiple spots" in out
        and candidates[0] != anchor
    ):
        retry_anchor = candidates[0]
        rc, out, info = write_comment(
            target_file, para_path, pid, retry_anchor, text, author, initials
        )
        if rc == 0:
            used_anchor = info.get("anchor", retry_anchor)
            print(f"锚点 {anchor!r} 在段落内不唯一，已回退到整段")
    close_file(target_file)

    if args.dry_run:
        shutil.rmtree(tmp, ignore_errors=True)
    if rc != 0:
        if backup:
            close_file(review_docx)
            os.replace(backup, review_docx)
        print(out)
        return 1
    if backup:
        backup.unlink(missing_ok=True)

    if info.get("note"):
        print(info["note"])
    word_comment_id = info.get("comment_id") or ""
    suffix = " (dry-run)" if args.dry_run else ""
    print(f"comment c{word_comment_id} added{suffix}, anchored to {used_anchor!r}")
    if args.dry_run:
        return 0

    ledger = load_json(review_dir / "comments.json")
    ledger_id = f"C{len(ledger.get('comments', [])) + 1}"
    ledger.setdefault("comments", []).append(
        {
            "id": ledger_id,
            "comment_ref": f"c{word_comment_id}",
            "block": bid,
            "ref": ref,
            "para_id": pid,
            "anchor": used_anchor,
            "text": text,
            "author": author,
            "suggestion": args.suggestion or "",
            "created_at": now(),
        }
    )
    save_json(review_dir / "comments.json", ledger)
    if suggestion:
        suggestion["status"] = "adopted"
        save_json(review_dir / "blocks.json", blocks)
    update_state(review_dir, "reviewing")
    print(f"{ledger_id} 已写入批注并记录（comment c{word_comment_id}）")
    return 0


def cmd_set(args):
    review_dir = resolve_review_dir(args.review_dir)
    blocks = load_blocks(review_dir)
    block = find_block(blocks, args.block)
    block["status"] = args.status
    if args.status != "pending":
        for s in blocks.get("suggestions", []):
            if s.get("block") == block["id"] and s.get("status", "pending") == "pending":
                s["status"] = "dismissed"
    save_json(review_dir / "blocks.json", blocks)
    remaining = [b["id"] for b in blocks["blocks"] if b.get("status", "pending") == "pending"]
    update_state(review_dir, "completed" if not remaining else "reviewing")
    print(f"{block['id']} -> {args.status}")
    print(f"剩余未处理块: {', '.join(remaining) if remaining else '无'}")
    return 0


def cmd_status(args):
    review_dir = resolve_review_dir(args.review_dir)
    state = load_json(review_dir / "state.json")
    ledger = load_json(review_dir / "comments.json")
    lines = [
        f"DOC {state.get('doc')}",
        f"REVIEW_DOCX {state.get('review_docx')}",
        f"PHASE {state.get('phase')}",
        f"COMMENTS {len(ledger.get('comments', []))}",
    ]
    bp = review_dir / "blocks.json"
    if bp.is_file():
        blocks = load_json(bp)
        bl = blocks.get("blocks", [])
        counts = {}
        for b in bl:
            st = b.get("status", "pending")
            counts[st] = counts.get(st, 0) + 1
        lines.append(
            "BLOCKS "
            + " ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        )
        pending = [b["id"] for b in bl if b.get("status", "pending") == "pending"]
        lines.append(f"PENDING {', '.join(pending) if pending else '无'}")
        sugs = blocks.get("suggestions", [])
        if sugs:
            sc = {}
            for s in sugs:
                st = s.get("status", "pending")
                sc[st] = sc.get(st, 0) + 1
            lines.append("SUGGESTIONS " + " ".join(f"{k}={v}" for k, v in sorted(sc.items())))
    else:
        lines.append("BLOCKS 尚未生成 blocks.json")
    print("\n".join(lines))
    return 0


def cmd_finish(args):
    require_officecli()
    review_dir = resolve_review_dir(args.review_dir)
    state = load_json(review_dir / "state.json")
    ledger = load_json(review_dir / "comments.json")
    blocks = load_blocks(review_dir)
    review_docx = Path(state["review_docx"])
    if not review_docx.is_file():
        sys.exit(f"审阅副本不存在: {review_docx}")

    res = oc(review_docx, "validate")
    out = (res.stdout + res.stderr).strip()
    if out:
        print(out)
    close_file(review_docx)
    if res.returncode != 0:
        sys.stderr.write("officecli validate 未通过，review.docx 需要检查\n")
        return 1

    _, data = oc_json(review_docx, "query", "comment")
    file_comments = data.get("data", {}).get("results", [])
    by_id = {
        str((c.get("format") or {}).get("id") or ""): c for c in file_comments
    }
    missing = [
        c
        for c in ledger.get("comments", [])
        if (c.get("comment_ref") or "").lstrip("c") not in by_id
    ]
    close_file(review_docx)
    if missing:
        sys.stderr.write(
            "批注台账与 review.docx 不一致，缺少: "
            + ", ".join(c["id"] for c in missing)
            + "\n"
        )
        return 1

    update_state(review_dir, "completed")
    for c in ledger.get("comments", []):
        print(
            f"COMMENT {c['id']} {c.get('block')} [原 {c.get('ref')}] "
            f"锚点={c.get('anchor')!r} 批注={c.get('text')!r}"
        )
    bl = blocks.get("blocks", [])
    comp = {
        "comments": len(ledger.get("comments", [])),
        "passed": len([b for b in bl if b.get("status") == "passed"]),
        "skipped": len([b for b in bl if b.get("status") == "skipped"]),
        "done": len([b for b in bl if b.get("status") == "done"]),
        "pending": len([b for b in bl if b.get("status", "pending") == "pending"]),
        "adopted": len([s for s in blocks.get("suggestions", []) if s.get("status") == "adopted"]),
        "suggestions": len(blocks.get("suggestions", [])),
    }
    print("SUMMARY " + json.dumps(comp, ensure_ascii=False))
    skipped = [b["id"] for b in bl if b.get("status") == "skipped"]
    if skipped:
        print("SKIPPED " + ", ".join(skipped))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="建立审阅目录与审阅副本，抽取 source.json")
    p.add_argument("docx")
    p.add_argument("--review-dir")
    p.add_argument("--restart", action="store_true", help="备份旧目录并重新开始")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("render", help="打印某个块的展示 Markdown")
    p.add_argument("review_dir")
    p.add_argument("--block", required=True)
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("annotate", help="把一条批注写进 review.docx 并记账")
    p.add_argument("review_dir")
    p.add_argument("--block", required=True)
    p.add_argument("--para", type=int, help="块内段落序号（展示里的 [N]）")
    p.add_argument("--ref", type=int, help="源单元编号 n（source.json）")
    p.add_argument("--cell", help="表格单元格 行,列（从 1 开始）")
    p.add_argument("--para-id", help="段落 paraId（覆盖自动推断）")
    p.add_argument("--anchor", help="批注锚定的原文片段（段落内需唯一；采纳带 anchor 的建议时可省）")
    p.add_argument("--text", help="批注文案（采纳建议时可省，用建议文案）")
    p.add_argument("--suggestion", help="采纳的建议编号 S#")
    p.add_argument("--author")
    p.add_argument("--initials")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_annotate)

    p = sub.add_parser("set", help="更新块的审阅状态")
    p.add_argument("review_dir")
    p.add_argument("--block", required=True)
    p.add_argument("--status", required=True, choices=["pending", "passed", "skipped", "done"])
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("status", help="查看进度")
    p.add_argument("review_dir")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("finish", help="用 officecli 校验 review.docx 并汇总结果")
    p.add_argument("review_dir")
    p.set_defaults(func=cmd_finish)
    return ap


def main():
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
