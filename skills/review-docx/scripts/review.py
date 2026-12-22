#!/usr/bin/env python3
"""review-docx helper.

Subcommands:
  init      create review workspace + review.docx copy, extract source.json
  render    print one block from blocks.json + source.json as markdown
  annotate  write one Word comment into review.docx and record it in comments.json
  set       update block status (passed / skipped / done)
  status    print progress summary
  finish    run kimi-word verify gate on review.docx and print summary
"""
import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W14 = "http://schemas.microsoft.com/office/word/2010/wordml"


def w(tag):
    return f"{{{W}}}{tag}"


def find_kimi_word(explicit=None):
    cands = []
    if explicit:
        cands.append(Path(explicit).expanduser())
    env = os.environ.get("KIMI_WORD_SKILL")
    if env:
        cands.append(Path(env).expanduser())
    cands.append(Path.home() / ".kimi-code/plugins/managed/kimi-word/skills/kimi-word")
    cands.append(Path("/Users/alfred/.kimi-code/plugins/managed/kimi-word/skills/kimi-word"))
    for c in cands:
        if (c / "scripts/verify/prep.py").is_file():
            return c.resolve()
    sys.exit("找不到 kimi-word 技能目录（用 --kimi-word 或环境变量 KIMI_WORD_SKILL 指定）")


def run_py(kimi, script, args):
    cmd = [sys.executable, str(kimi / "scripts/verify" / script), *args]
    return subprocess.run(cmd, capture_output=True, text=True)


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


# ---------------------------------------------------------------- extraction


def para_id(p):
    v = p.get(f"{{{W14}}}paraId")
    return v.upper() if v else None


def parse_styles(unpacked):
    path = unpacked / "word/styles.xml"
    if not path.is_file():
        return {}
    root = ET.parse(path).getroot()
    styles = {}
    for st in root.iter(w("style")):
        sid = st.get(w("styleId"))
        name_el = st.find(w("name"))
        name = name_el.get(w("val")) if name_el is not None else (sid or "")
        outline = None
        ppr = st.find(w("pPr"))
        if ppr is not None:
            ol = ppr.find(w("outlineLvl"))
            if ol is not None and ol.get(w("val"), "9").isdigit():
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
        if ol is not None and ol.get(w("val"), "9").isdigit():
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


def para_text(p):
    parts = []
    images = 0
    footnote_ids = []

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
            elif t in (w("drawing"), w("pict")):
                images += 1
                parts.append("[图片]")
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
    return "".join(parts), images, footnote_ids


def parse_notes(unpacked, part, tag):
    path = unpacked / "word" / part
    if not path.is_file():
        return {}
    root = ET.parse(path).getroot()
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


def parse_comments(unpacked):
    path = unpacked / "word/comments.xml"
    if not path.is_file():
        return {}
    root = ET.parse(path).getroot()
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


def extract_source(unpacked, doc_path, review_docx):
    doc_root = ET.parse(unpacked / "word/document.xml").getroot()
    body = doc_root.find(w("body"))
    styles = parse_styles(unpacked)
    comments_map = parse_comments(unpacked)
    footnotes_map = parse_notes(unpacked, "footnotes.xml", "footnote")
    units = []
    stack = []

    def add_paragraph(p):
        text, images, fns = para_text(p)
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
                "text": text,
                "section": section,
                "images": images,
                "footnotes": notes,
                "existing_comments": existing,
            }
        )

    def add_table(tbl):
        rows = []
        for tr in tbl.findall(w("tr")):
            row = []
            for tc in tr.findall(w("tc")):
                paras = []
                for p in tc.findall(w("p")):
                    text, _, _ = para_text(p)
                    paras.append({"text": text, "paraId": para_id(p)})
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
                "text": "\n".join(md_lines),
                "section": [t for _, t in stack],
                "cells": rows,
                "images": 0,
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
    doc = Path(args.docx).expanduser().resolve()
    if not doc.is_file() or doc.suffix.lower() != ".docx":
        sys.exit(f"不是有效的 .docx 文件: {doc}")
    kimi = find_kimi_word(args.kimi_word)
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
        print(f"旧审阅目录已备份: {backup}")

    review_dir.mkdir(parents=True)
    shutil.copy2(doc, review_docx)
    work = review_dir / ".work"
    p = run_py(kimi, "prep.py", [str(review_docx), "-o", str(work)])
    if p.returncode != 0:
        sys.stderr.write(p.stdout + p.stderr)
        sys.exit("prep.py 失败")
    p = run_py(kimi, "opc.py", ["pack", str(work / "unpacked"), str(review_docx)])
    if p.returncode != 0:
        sys.stderr.write(p.stdout + p.stderr)
        sys.exit("opc.py pack 失败（回填 paraId 未落盘）")

    source = extract_source(work / "unpacked", doc, review_docx)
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
    print(f"REVIEW_DIR {review_dir}")
    print(f"REVIEW_DOCX {review_docx}")
    print(f"UNITS {len(units)} (headings={len(headings)}, tables={len(tables)})")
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


def cmd_render(args):
    review_dir = resolve_review_dir(args.review_dir)
    source = load_json(review_dir / "source.json")
    blocks = load_blocks(review_dir)
    units = {u["n"]: u for u in source["units"]}
    block = find_block(blocks, args.block)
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
            lines.append(unit["text"])
        else:
            lines.append(f"**[{label}]** {unit['text']}")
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
            if unit:
                snippet = unit["text"].replace("\n", " ")[:40]
            note = d.get("note") or ""
            lines.append(f"- [原 {d.get('ref')}] {snippet} → {note}")
        lines.append("")
    sugs = [s for s in blocks.get("suggestions", []) if s.get("block") == bid]
    if sugs:
        lines.append("**💡 建议**")
        for s in sugs:
            status = s.get("status", "pending")
            suffix = "" if status == "pending" else f"（{status}）"
            lines.append(f"- {s['id']} [{s.get('category', '')}]：{s.get('text', '')}{suffix}")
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
    review_dir = resolve_review_dir(args.review_dir)
    kimi = find_kimi_word(args.kimi_word)
    source = load_json(review_dir / "source.json")
    blocks = load_blocks(review_dir)
    units = {u["n"]: u for u in source["units"]}
    block = find_block(blocks, args.block)
    bid = block["id"]
    if args.para is not None and args.ref is not None:
        sys.exit("--para 与 --ref 二选一")
    if args.para is not None:
        if not 1 <= args.para <= len(block.get("unit_refs", [])):
            sys.exit(f"块 {bid} 只有 {len(block.get('unit_refs', []))} 段")
        ref = block["unit_refs"][args.para - 1]
    elif args.ref is not None:
        ref = args.ref
    else:
        sys.exit("需要 --para（块内段落序号）或 --ref（源单元编号 n）")
    unit = units.get(ref)
    if unit is None:
        sys.exit(f"源单元 ref={ref} 不存在")

    pid = None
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
        hit = [p for p in paras if args.anchor in p["text"]]
        pick = (hit or paras or [None])[0]
        if not pick:
            sys.exit(f"单元格 {args.cell} 里没有带 paraId 的段落")
        pid = pick["paraId"]
    else:
        pid = unit.get("paraId")
        if not pid:
            sys.exit("表格单元请用 --cell 或 --para-id 指定批注落点")

    paras = unit_paragraphs(unit)
    candidates = [p["text"] for p in paras if p["paraId"] == pid] or [unit["text"]]
    if not any(args.anchor in t for t in candidates):
        sys.exit(
            f"锚点文字在段落 #{pid} 里找不到: {args.anchor!r}\n段落原文: {candidates[0][:200]!r}"
        )

    review_docx = Path(source["review_docx"])
    if not review_docx.is_file():
        sys.exit(f"审阅副本不存在: {review_docx}")
    author = args.author or os.environ.get("REVIEW_AUTHOR") or getpass.getuser()
    initials = args.initials or (author[:1].upper() if author else "R")
    cmd = [
        sys.executable,
        str(kimi / "scripts/verify/comment.py"),
        str(review_docx),
        args.text,
        "--anchor",
        args.anchor,
        "--at",
        f"#{pid}",
        "--author",
        author,
        "--initials",
        initials,
    ]
    if args.dry_run:
        cmd.append("--dry-run")
    p = subprocess.run(cmd, capture_output=True, text=True)
    out = (p.stdout + p.stderr).strip()
    print(out)
    if p.returncode != 0:
        return 1
    if args.dry_run:
        return 0
    m = re.search(r"comment (c\d+) added", p.stdout)
    cref = m.group(1) if m else ""
    ledger = load_json(review_dir / "comments.json")
    cid = f"C{len(ledger.get('comments', [])) + 1}"
    ledger.setdefault("comments", []).append(
        {
            "id": cid,
            "comment_ref": cref,
            "block": bid,
            "ref": ref,
            "para_id": pid,
            "anchor": args.anchor,
            "text": args.text,
            "author": author,
            "suggestion": args.suggestion or "",
            "created_at": now(),
        }
    )
    save_json(review_dir / "comments.json", ledger)
    if args.suggestion:
        found = False
        for s in blocks.get("suggestions", []):
            if s.get("id") == args.suggestion:
                s["status"] = "adopted"
                found = True
                break
        if not found:
            print(f"⚠ 没找到建议 {args.suggestion}，未更新采纳状态")
        else:
            save_json(review_dir / "blocks.json", blocks)
    state = load_json(review_dir / "state.json")
    state["phase"] = "reviewing"
    state["updated_at"] = now()
    save_json(review_dir / "state.json", state)
    print(f"{cid} 已写入批注并记录（comment {cref or '?'}）")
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
    state = load_json(review_dir / "state.json")
    remaining = [b["id"] for b in blocks["blocks"] if b.get("status", "pending") == "pending"]
    state["phase"] = "completed" if not remaining else "reviewing"
    state["updated_at"] = now()
    save_json(review_dir / "state.json", state)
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
    review_dir = resolve_review_dir(args.review_dir)
    state = load_json(review_dir / "state.json")
    ledger = load_json(review_dir / "comments.json")
    blocks = load_blocks(review_dir)
    kimi = find_kimi_word(args.kimi_word)
    review_docx = Path(state["review_docx"])
    baseline = review_dir / ".work/baseline.docx"
    verify_args = [str(review_docx)]
    if baseline.is_file():
        verify_args += ["--baseline", str(baseline)]
    p = run_py(kimi, "verify.py", verify_args)
    out = (p.stdout + p.stderr).strip()
    if out:
        print(out[-2000:])
    if p.returncode != 0:
        sys.stderr.write("verify 未通过，review.docx 需要检查\n")
        return 1
    state["phase"] = "completed"
    state["updated_at"] = now()
    save_json(review_dir / "state.json", state)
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
    p.add_argument("--kimi-word")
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
    p.add_argument("--anchor", required=True, help="批注锚定的原文片段（段落内需唯一）")
    p.add_argument("--text", required=True, help="批注文案")
    p.add_argument("--suggestion", help="采纳的建议编号 S#")
    p.add_argument("--author")
    p.add_argument("--initials")
    p.add_argument("--kimi-word")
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

    p = sub.add_parser("finish", help="跑 verify 并汇总结果")
    p.add_argument("review_dir")
    p.add_argument("--kimi-word")
    p.set_defaults(func=cmd_finish)
    return ap


def main():
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
