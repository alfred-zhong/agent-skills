#!/usr/bin/env python3
"""抓取 daily-news 的原始素材，输出到 cache/<date>.json。

零依赖：清单用内置的 YAML 子集解析器读，抓取只用标准库。
抓取健康状态写 source-state.json，不碰 sources.yaml（保持人可读、git diff 干净）。

用法：
  python3 collect.py                # 按窗口抓取，写当天缓存
  python3 collect.py --check-only   # 只体检，不写缓存
  python3 collect.py --window-hours 36
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import html as htmllib
import os
import re
import sys
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.etree import ElementTree as ET

HOME = Path(os.environ.get("DAILY_NEWS_HOME", "~/fun/daily-news")).expanduser()
SKILL_DIR = Path(__file__).resolve().parent.parent
SEED = SKILL_DIR / "sources.seed.yaml"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
TIMEOUT = 20


# ---------------------------------------------------------------- config

def parse_scalar(raw):
    v = raw.strip()
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v.strip("'\"")


def strip_comment(line):
    out, quote = [], None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out)


def parse_yaml(text):
    """只支持本清单用到的子集：顶层 section + 列表项 + 标量/内联列表。"""
    data, section, item = {}, None, None
    for raw in text.splitlines():
        line = strip_comment(raw).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if indent == 0 and body.endswith(":"):
            section = body[:-1].strip()
            data[section] = []
            item = None
            continue
        if section is None:
            continue
        if body.startswith("- "):
            item = {}
            data[section].append(item)
            body = body[2:].strip()
        if item is None or ":" not in body:
            continue
        key, _, val = body.partition(":")
        key, val = key.strip(), val.strip()
        if val:
            item[key] = parse_scalar(val)
        else:
            item[key] = True
    return data


def load_config():
    HOME.mkdir(parents=True, exist_ok=True)
    path = HOME / "sources.yaml"
    if not path.exists():
        path.write_text(SEED.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"[init] 已从 seed 创建 {path}")
    cfg = parse_yaml(path.read_text(encoding="utf-8"))
    for row in cfg.get("sources", []) + cfg.get("accounts", []):
        row.setdefault("enabled", True)
        row.setdefault("tier", "core")
        row.setdefault("tags", [])
        row.setdefault("weight", 5)
    return cfg


# ---------------------------------------------------------------- http

def fetch(url, timeout=TIMEOUT, attempts=3):
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    raw = gzip.decompress(raw)
                return raw
        except Exception as exc:
            last = exc
            time.sleep(0.6 * (attempt + 1))
    raise last


def text_of(node, path, default=""):
    el = node.find(path)
    return (el.text or default).strip() if el is not None else default


def clean_html(s, limit=600):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = htmllib.unescape(s).replace("\u00a0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


TRACKING = re.compile(
    r"^(utm_[a-z_]+|fbclid|gclid|yclid|msclkid|spm|scm|ncid|cmpid|mkt_tok|trk|"
    r"ref_src|ref_url|share_source|igshid|_hsenc|_hsmi|mc_cid|mc_eid)$"
)


def clean_url(url):
    """剥掉追踪参数，保留 ?id= 这类业务参数。"""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.query:
        return url
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING.match(k)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def to_iso(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()
    value = str(value).strip()
    if not value:
        return None
    for parser in (
        lambda v: dt.datetime.fromisoformat(v.replace("Z", "+00:00")),
        parsedate_to_datetime,
    ):
        try:
            d = parser(value)
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            return d.isoformat()
        except Exception:
            continue
    return None


# ---------------------------------------------------------------- fetchers

def rss_items(src, limit=30):
    raw = fetch(src["url"])
    if b"<rss" not in raw[:2000] and b"<feed" not in raw[:2000]:
        raise RuntimeError("返回的不是 RSS（可能已改成跳转页或付费墙）")
    root = ET.fromstring(raw)
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    out = []
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        if tag == "item":
            title = text_of(node, "title")
            link = text_of(node, "link") or text_of(node, "guid")
            pub = text_of(node, "pubDate") or text_of(node, "{http://purl.org/dc/elements/1.1/}date")
            summary = text_of(node, "description")
        else:
            title = text_of(node, "atom:title", "")
            link_el = node.find("atom:link", ns)
            link = link_el.get("href", "") if link_el is not None else ""
            pub = text_of(node, "atom:updated") or text_of(node, "atom:published")
            summary = text_of(node, "atom:summary")
        if not title:
            continue
        out.append({
            "title": clean_html(title, 200),
            "url": link.strip(),
            "published": to_iso(pub),
            "summary": clean_html(summary, 500),
        })
        if len(out) >= limit:
            break
    return out


def hn_items(src, limit=40):
    ids = json.loads(fetch("https://hacker-news.firebaseio.com/v0/topstories.json"))[:limit]

    def one(item_id):
        try:
            item = json.loads(fetch(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json"))
        except Exception:
            return None
        if not item or item.get("type") != "story":
            return None
        return {
            "title": item.get("title", ""),
            "url": item.get("url") or f"https://news.ycombinator.com/item?id={item_id}",
            "hn_url": f"https://news.ycombinator.com/item?id={item_id}",
            "published": to_iso(item.get("time")),
            "score": item.get("score", 0),
            "comments": item.get("descendants", 0),
        }

    with cf.ThreadPoolExecutor(10) as ex:
        items = [x for x in ex.map(one, ids) if x]
    return sorted(items, key=lambda x: x["score"], reverse=True)


def github_items(src, limit=12):
    page = fetch("https://github.com/trending?since=daily").decode("utf-8", "ignore")
    out = []
    for block in re.findall(r'<article class="Box-row">(.*?)</article>', page, re.S):
        repo = re.search(r'<h2[^>]*>.*?href="/([^"]+)"', block, re.S)
        if not repo:
            continue
        desc = re.search(r'<p class="col-9[^"]*">(.*?)</p>', block, re.S)
        stars = re.search(r'([\d,]+)\s*stars today', block)
        name = repo.group(1).strip()
        out.append({
            "title": name,
            "url": f"https://github.com/{name}",
            "published": None,
            "summary": clean_html(desc.group(1), 200) if desc else "",
            "stars_today": stars.group(1) if stars else "",
        })
        if len(out) >= limit:
            break
    return out


X_HEAD = re.compile(r'^(?:Pinned\s+)?(.{0,60}?)\s@(\w+)\s+')
X_TIME = re.compile(r'^(?:\d+\s*[smhd]|(?:\w{3} )?\d{1,2}(?:, \d{4})?)\s+')


def x_items(src, limit=5):
    handle = src["handle"]
    page = fetch(f"https://x.com/{handle}").decode("utf-8", "ignore")
    if "doesn’t exist" in page or "doesn't exist" in page:
        raise RuntimeError(f"@{handle} 不存在")
    out = []
    for block in re.findall(r"<article.*?</article>", page, re.S):
        # 时间戳只存在于页面里的 <script> 中，必须先取再剥脚本
        stamps = [int(x) for x in re.findall(r'"timestamp":(\d{13})', block)]
        if not stamps:
            continue
        pinned = "Pinned" in clean_html(block[:3000], 3000)[:40]
        body = clean_html(re.sub(r"<script.*?</script>", " ", block, flags=re.S), 1200)
        body = X_HEAD.sub("", body, count=1)
        body = X_TIME.sub("", body, count=1)
        if not body or body.startswith("@"):
            continue
        status = re.search(rf'href="/{re.escape(handle)}/status/(\d+)"', block)
        out.append({
            "title": body[:120],
            "text": body[:500],
            "url": f"https://x.com/{handle}/status/{status.group(1)}" if status else f"https://x.com/{handle}",
            "published": to_iso(stamps[0] / 1000),
            "handle": handle,
            "pinned": pinned,
        })
        if len(out) >= limit:
            break
    return out


FETCHERS = {"rss": rss_items, "hn": hn_items, "github-trending": github_items, "x": x_items}


def run_one(src, kind):
    started = time.time()
    try:
        items = FETCHERS[kind](src)
        return {"ok": True, "items": items, "ms": int((time.time() - started) * 1000), "error": None}
    except Exception as exc:  # 单源失败不影响整份简报
        name = src.get("id") or src.get("handle")
        return {"ok": False, "items": [], "ms": int((time.time() - started) * 1000), "error": f"{name}: {type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------- main

def within(item, since):
    if not since:
        return True
    published = item.get("published")
    if not published:
        return True
    try:
        return dt.datetime.fromisoformat(published) >= since
    except Exception:
        return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--window-hours", type=int, default=36)
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--cache", default=None, help="缓存文件名，默认按当天日期")
    args = ap.parse_args()

    cfg = load_config()
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(hours=args.window_hours)
    today = dt.datetime.now().strftime("%Y-%m-%d")

    jobs = []
    for src in cfg.get("sources", []):
        if src["enabled"]:
            jobs.append((src, src.get("type")))
    for acc in cfg.get("accounts", []):
        if acc["enabled"]:
            jobs.append((acc, "x"))
    jobs = [(s, t) for s, t in jobs if t in FETCHERS]

    results, items = [], []
    with cf.ThreadPoolExecutor(12) as ex:
        futures = {ex.submit(run_one, s, t): (s, t) for s, t in jobs}
        for fut in cf.as_completed(futures):
            src, kind = futures[fut]
            res = fut.result()
            name = src.get("id") or src.get("handle")
            label = src.get("name") or (f"@{src['handle']}" if src.get("handle") else name)
            kept = [i for i in res["items"] if within(i, since)]
            for i in kept:
                i["url"] = clean_url(i["url"])
                i.update({"source": name, "source_name": label, "kind": kind, "tier": src["tier"],
                          "tags": src["tags"], "weight": src["weight"]})
            items.extend(kept)
            results.append({
                "source": name, "kind": kind, "tier": src["tier"],
                "ok": res["ok"], "fetched": len(res["items"]), "kept": len(kept),
                "ms": res["ms"], "error": res["error"],
            })

    # 同一事件多源报道：按标题归一后去重，保留权重最高的一条，其余记为 corroborates
    items.sort(key=lambda i: (i.get("published") or "", i["weight"]), reverse=True)
    seen, merged = {}, []
    for it in items:
        key = re.sub(r"\W+", "", it["title"].lower())[:40]
        if key and key in seen:
            seen[key]["corroborates"].append({
                "source": it["source"],
                "source_name": it["source_name"],
                "url": it["url"],
                "discussion": it.get("hn_url"),
                "weight": it["weight"],
            })
            continue
        it["corroborates"] = []
        if key:
            seen[key] = it
        merged.append(it)

    for it in merged:
        it["corroborates"].sort(key=lambda c: -c.get("weight", 0))

    results.sort(key=lambda r: (not r["ok"], -r["fetched"], r["source"]))
    state = update_state(results)

    payload = {
        "generated_at": now.isoformat(),
        "window": {"from": since.isoformat(), "to": now.isoformat(), "hours": args.window_hours},
        "stats": {
            "sources_total": len(results),
            "sources_ok": sum(r["ok"] for r in results),
            "items_raw": sum(r["fetched"] for r in results),
            "items_kept": len(merged),
        },
        "sources": results,
        "items": merged,
    }

    if not args.check_only:
        cache_dir = HOME / "cache"
        cache_dir.mkdir(exist_ok=True)
        path = cache_dir / (args.cache or f"{today}.json")
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[cache] {path}")

    print(f"\n窗口 {args.window_hours}h ｜ 源 {payload['stats']['sources_ok']}/{len(results)} 正常 "
          f"｜ 抓取 {payload['stats']['items_raw']} 条，窗口内 {len(merged)} 条\n")
    width = max(len(r["source"]) for r in results) if results else 10
    for r in results:
        flag = "ok  " if r["ok"] else "FAIL"
        note = r["error"] if r["error"] else f"{r['kept']}/{r['fetched']}"
        print(f"  {flag} {r['source']:<{width}}  {r['ms']:>5}ms  {note}")

    if state["changed"]:
        print(f"\n[state] 停用 {len(state['disabled'])} 个连续失败源：{', '.join(state['disabled']) or '无'}")
    return 0


def update_state(results):
    """连续 3 次失败自动停用，只改 sources.yaml 的 enabled 标记，不删条目。"""
    path = HOME / "source-state.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    disabled = []
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    for r in results:
        cur = state.setdefault(r["source"], {"fails": 0})
        if r["ok"]:
            cur["fails"] = 0
            cur["last_ok"] = now
            cur["items"] = r["fetched"]
        else:
            cur["fails"] = cur.get("fails", 0) + 1
            cur["last_error"] = r["error"]
            cur["last_fail"] = now
            if cur["fails"] >= 3:
                disabled.append(r["source"])
    changed = False
    if disabled:
        changed = toggle_sources(disabled)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"changed": changed, "disabled": disabled}


def toggle_sources(names):
    """把 sources.yaml 里指定条目的 enabled 改成 false，行级编辑以保留注释和顺序。"""
    path = HOME / "sources.yaml"
    lines = path.read_text(encoding="utf-8").splitlines()
    out, current, touched = [], None, False
    for line in lines:
        m = re.match(r"\s*-?\s*(id|handle):\s*(\S+)", line)
        if m:
            current = m.group(2).strip("'\"")
        if current in names and re.match(r"\s*enabled:\s*true", line):
            line = line.replace("enabled: true", "enabled: false")
            touched = True
        out.append(line)
    if touched:
        path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return touched


if __name__ == "__main__":
    sys.exit(main())
