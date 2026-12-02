#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
T3 Code 社区技巧与更新每日汇总（GitHub Actions + 邮箱推送 · 全中文版）

特性：
- 零第三方依赖（纯 Python 标准库），秒级启动
- 多源抓取：
  1. GitHub Releases（pingdotgg/t3code 正式版 + 最新 Nightly）
  2. Linux.do 专属热帖（site:linux.do/t/topic 自动去楼层/翻页重）
  3. 中文社区与教程（知乎 / V2EX / 掘金 / 科技媒体）
  4. GitHub Discussions 官方讨论
  5. 英文社区（Google News EN / Hacker News / Reddit 兜底）
- 全量中文翻译：优先调用 GitHub Actions 免费 GitHub Models 润色翻译 + 大白话总结；
  任意未翻译的英文标题/摘要均自动走 Google Translate 免费接口兜底，确保整封邮件全中文易读
- 自动去重（state/seen.json）：有新内容才发邮件，没更新不打扰
- 默认发往 QQ 邮箱 SMTP（418796833@qq.com）
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

BEIJING = timezone(timedelta(hours=8))
DEFAULT_MAIL = "418796833@qq.com"
DEFAULT_SMTP_HOST = "smtp.qq.com"
DEFAULT_SMTP_PORT = 465
STATE_PATH = Path(__file__).resolve().parent / "state" / "seen.json"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

T3CODE_RE = re.compile(r"\bt3[\s._-]?code\b|pingdotgg/t3code", re.IGNORECASE)
TAG_STRIP_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
LATIN_RE = re.compile(r"[A-Za-z]")
LINUXDO_NOISE_RE = re.compile(
    r"(?:\s*-\s*#\d+\s*[，,]\s*来自[^-]+|\s*-\s*第\s*\d+\s*页|\s*-\s*(?:搞七捻三|开发调优|福利羊毛|前沿快讯|资源荟萃|文档共建|软件调试|LINUX\s*DO|Linux\.do))+",
    re.IGNORECASE,
)


def log(msg: str) -> None:
    now = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def clean_text(raw: str | None, max_len: int = 240) -> str:
    if not raw:
        return ""
    text = html.unescape(TAG_STRIP_RE.sub(" ", raw))
    text = WS_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def clean_linuxdo_title(title: str) -> str:
    cleaned = LINUXDO_NOISE_RE.sub("", title).strip(" -|·")
    return cleaned or title


def needs_zh_translation(text: str) -> bool:
    """判断文本是否主要为英文/外文，需要翻译成中文。"""
    if not text or not LATIN_RE.search(text):
        return False
    cjk_count = len(CJK_RE.findall(text))
    latin_count = len(LATIN_RE.findall(text))
    # 英文字符明显多于中文，且中文占比低
    return latin_count >= 10 and (cjk_count * 3 < latin_count)


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 20) -> str:
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 55,
) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def make_item_id(category: str, url: str, title: str) -> str:
    if "news.google.com" in url or category == "Linux.do 热帖":
        base = clean_linuxdo_title(title) if category == "Linux.do 热帖" else title
        norm = f"gnews|{re.sub(r'[^0-9a-zA-Z\u4e00-\u9fff]+', '', base.lower())}"
    else:
        parsed = urllib.parse.urlsplit(url.strip())
        norm = f"{category}|{parsed.netloc.lower()}{parsed.path.rstrip('/')}"
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def is_t3code_related(title: str, snippet: str = "", url: str = "") -> bool:
    blob = f"{title} {snippet} {url}"
    return bool(T3CODE_RE.search(blob))


# ================= 抓取各社区源 =================


def fetch_github_releases() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    seen_nightly = False
    try:
        data = json.loads(
            http_get(
                "https://api.github.com/repos/pingdotgg/t3code/releases?per_page=15",
                headers=headers,
            )
        )
        for rel in data:
            tag = str(rel.get("tag_name") or "").strip()
            name = str(rel.get("name") or tag).strip()
            url = str(rel.get("html_url") or "").strip()
            if not tag or not url:
                continue
            if tag.startswith("mobile-"):
                continue
            is_nightly = "nightly" in tag.lower() or "nightly" in name.lower()
            if is_nightly:
                if seen_nightly:
                    continue
                seen_nightly = True
            body = clean_text(rel.get("body") or "", max_len=280)
            pub = str(rel.get("published_at") or "")[:10]
            display_title = name if tag in name else f"{name} ({tag})"
            items.append(
                {
                    "id": make_item_id("release", url, tag),
                    "category": "官方版本更新",
                    "source": "GitHub Release",
                    "title": display_title,
                    "url": url,
                    "published": pub,
                    "snippet": body,
                }
            )
        if items:
            log(f"GitHub Releases API: 获取 {len(items)} 条（已折叠重复 Nightly）")
            return items[:3]
    except Exception as exc:
        log(f"GitHub Releases API 失败，切换 Atom 兜底: {exc}")

    try:
        xml_text = http_get("https://github.com/pingdotgg/t3code/releases.atom")
        root = ET.fromstring(xml_text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns):
            title = clean_text(entry.findtext("a:title", default="", namespaces=ns), 140)
            link_el = entry.find("a:link", ns)
            url = link_el.attrib.get("href", "").strip() if link_el is not None else ""
            if not title or not url:
                continue
            if title.lower().startswith("mobile-"):
                continue
            if "nightly" in title.lower():
                if seen_nightly:
                    continue
                seen_nightly = True
            updated = clean_text(entry.findtext("a:updated", default="", namespaces=ns), 20)[:10]
            content = clean_text(entry.findtext("a:content", default="", namespaces=ns), 260)
            items.append(
                {
                    "id": make_item_id("release", url, title),
                    "category": "官方版本更新",
                    "source": "GitHub Release",
                    "title": title,
                    "url": url,
                    "published": updated,
                    "snippet": content,
                }
            )
        log(f"GitHub Releases Atom: 获取 {len(items)} 条")
    except Exception as exc:
        log(f"GitHub Releases Atom 失败: {exc}")

    return items[:3]


def fetch_linuxdo_topics() -> list[dict[str, str]]:
    """专门抓取 Linux.do 上与 T3 Code 相关的主题帖，自动合并同帖不同楼层/页码。"""
    items: list[dict[str, str]] = []
    seen_norm: set[str] = set()
    queries = [
        'site:linux.do/t/topic "T3 Code" when:30d',
        "site:linux.do/t/topic t3code when:30d",
        'site:linux.do "T3 Code" when:30d',
    ]
    for q in queries:
        url = (
            "https://news.google.com/rss/search?"
            + urllib.parse.urlencode({"q": q, "hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"})
        )
        try:
            xml_text = http_get(url)
            root = ET.fromstring(xml_text)
            for node in root.findall(".//item"):
                raw_title = clean_text(node.findtext("title"), 180)
                link = (node.findtext("link") or "").strip()
                pub_raw = (node.findtext("pubDate") or "").strip()
                desc = clean_text(node.findtext("description"), 220)
                if not raw_title or not link:
                    continue
                if not is_t3code_related(raw_title, desc, link):
                    continue
                title = clean_linuxdo_title(raw_title)
                norm = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", title.lower())
                if not norm or norm in seen_norm:
                    continue
                seen_norm.add(norm)
                published = ""
                if pub_raw:
                    try:
                        dt = datetime.strptime(pub_raw, "%a, %d %b %Y %H:%M:%S %Z")
                        published = dt.strftime("%Y-%m-%d")
                    except Exception:
                        published = pub_raw[:16]
                items.append(
                    {
                        "id": make_item_id("Linux.do 热帖", link, title),
                        "category": "Linux.do 热帖",
                        "source": "Linux.do",
                        "title": title,
                        "url": link,
                        "published": published,
                        "snippet": "",
                    }
                )
        except Exception as exc:
            log(f"Linux.do 抓取 ({q}) 失败: {exc}")

    # 按日期倒序，优先最新帖子
    items.sort(key=lambda x: x.get("published") or "", reverse=True)
    log(f"Linux.do 专栏: 去重后获取 {len(items)} 条")
    return items[:12]


def fetch_github_discussions() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    try:
        xml_text = http_get("https://github.com/pingdotgg/t3code/discussions.atom")
        root = ET.fromstring(xml_text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns)[:10]:
            title = clean_text(entry.findtext("a:title", default="", namespaces=ns), 160)
            link_el = entry.find("a:link", ns)
            url = link_el.attrib.get("href", "").strip() if link_el is not None else ""
            updated = clean_text(entry.findtext("a:updated", default="", namespaces=ns), 20)[:10]
            content = clean_text(entry.findtext("a:content", default="", namespaces=ns), 220)
            if not title or not url:
                continue
            items.append(
                {
                    "id": make_item_id("discussion", url, title),
                    "category": "GitHub 官方讨论",
                    "source": "GitHub Discussions",
                    "title": title,
                    "url": url,
                    "published": updated,
                    "snippet": content,
                }
            )
        log(f"GitHub Discussions Atom: 获取 {len(items)} 条")
    except Exception as exc:
        log(f"GitHub Discussions 抓取失败: {exc}")
    return items


def fetch_google_news_rss(
    query: str,
    hl: str,
    gl: str,
    ceid: str,
    category: str,
    source_prefix: str,
    limit: int = 8,
    exclude_linuxdo: bool = False,
) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    url = (
        "https://news.google.com/rss/search?"
        + urllib.parse.urlencode({"q": query, "hl": hl, "gl": gl, "ceid": ceid})
    )
    try:
        xml_text = http_get(url)
        root = ET.fromstring(xml_text)
        for node in root.findall(".//item"):
            title = clean_text(node.findtext("title"), 180)
            link = (node.findtext("link") or "").strip()
            pub_raw = (node.findtext("pubDate") or "").strip()
            source_name = clean_text(node.findtext("source"), 60) or source_prefix
            desc = clean_text(node.findtext("description"), 220)
            if not title or not link:
                continue
            if exclude_linuxdo and ("linux do" in title.lower() or "linux.do" in source_name.lower()):
                continue
            if not is_t3code_related(title, desc, link):
                continue
            published = ""
            if pub_raw:
                try:
                    dt = datetime.strptime(pub_raw, "%a, %d %b %Y %H:%M:%S %Z")
                    published = dt.strftime("%Y-%m-%d")
                except Exception:
                    published = pub_raw[:16]
            norm_t = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", title.lower())
            norm_d = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", desc.lower())
            clean_desc = "" if (not desc or norm_d == norm_t or norm_t in norm_d) else desc
            items.append(
                {
                    "id": make_item_id("news", link, title),
                    "category": category,
                    "source": source_name,
                    "title": title,
                    "url": link,
                    "published": published,
                    "snippet": clean_desc,
                }
            )
            if len(items) >= limit:
                break
        log(f"{source_prefix}: 获取 {len(items)} 条")
    except Exception as exc:
        log(f"{source_prefix} 抓取失败: {exc}")
    return items


def fetch_hacker_news() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for q in ('"T3 Code"', "t3code"):
        url = (
            "https://hn.algolia.com/api/v1/search_by_date?"
            + urllib.parse.urlencode({"query": q, "tags": "story", "hitsPerPage": 8})
        )
        try:
            data = json.loads(http_get(url))
            for hit in data.get("hits", []):
                oid = str(hit.get("objectID") or "")
                if not oid or oid in seen_ids:
                    continue
                seen_ids.add(oid)
                title = clean_text(hit.get("title"), 180)
                story_url = str(hit.get("url") or "").strip()
                hn_url = f"https://news.ycombinator.com/item?id={oid}"
                if not is_t3code_related(title, story_url, hn_url):
                    continue
                points = hit.get("points") or 0
                comments = hit.get("num_comments") or 0
                created = str(hit.get("created_at") or "")[:10]
                items.append(
                    {
                        "id": make_item_id("hn", hn_url, title),
                        "category": "英文社区与热议（已译）",
                        "source": f"Hacker News ({points}赞/{comments}评)",
                        "title": title,
                        "url": hn_url,
                        "published": created,
                        "snippet": "",
                    }
                )
        except Exception as exc:
            log(f"HN Algolia ({q}) 失败: {exc}")
    log(f"Hacker News: 获取 {len(items)} 条")
    return items[:5]


def fetch_reddit_best_effort() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    endpoints = [
        ("r/vibecoding", "https://www.reddit.com/r/vibecoding/search.json?q=t3code+OR+%22t3+code%22&restrict_sr=1&sort=new&t=month&limit=6"),
        ("r/ClaudeCode", "https://www.reddit.com/r/ClaudeCode/search.json?q=t3code+OR+%22t3+code%22&restrict_sr=1&sort=new&t=month&limit=6"),
    ]
    for sub, url in endpoints:
        try:
            raw = http_get(
                url,
                headers={"User-Agent": "t3code-daily-digest/1.0 (by /u/jeffworkflow)"},
                timeout=12,
            )
            data = json.loads(raw)
            for child in data.get("data", {}).get("children", []):
                post = child.get("data", {})
                title = clean_text(post.get("title"), 180)
                permalink = str(post.get("permalink") or "").strip()
                selftext = clean_text(post.get("selftext"), 200)
                if not title or not permalink:
                    continue
                if not is_t3code_related(title, selftext, permalink):
                    continue
                full_url = f"https://www.reddit.com{permalink}"
                created_utc = post.get("created_utc")
                pub = (
                    datetime.fromtimestamp(created_utc, tz=BEIJING).strftime("%Y-%m-%d")
                    if created_utc
                    else ""
                )
                score = post.get("score", 0)
                comments = post.get("num_comments", 0)
                items.append(
                    {
                        "id": make_item_id("reddit", full_url, title),
                        "category": "英文社区与热议（已译）",
                        "source": f"Reddit {sub} ({score}赞/{comments}评)",
                        "title": title,
                        "url": full_url,
                        "published": pub,
                        "snippet": selftext,
                    }
                )
        except Exception as exc:
            log(f"Reddit {sub} 跳过（可能限流）: {exc}")
    if items:
        log(f"Reddit: 获取 {len(items)} 条")
    return items[:5]


def collect_all_items() -> list[dict[str, str]]:
    collected: list[dict[str, str]] = []
    collected.extend(fetch_github_releases())
    collected.extend(fetch_linuxdo_topics())
    collected.extend(
        fetch_google_news_rss(
            query='("T3 Code" OR t3code) when:14d',
            hl="zh-CN",
            gl="CN",
            ceid="CN:zh-Hans",
            category="中文社区与实战教程",
            source_prefix="Google News 中文",
            limit=6,
            exclude_linuxdo=True,
        )
    )
    collected.extend(
        fetch_google_news_rss(
            query='(site:v2ex.com OR site:zhihu.com OR site:juejin.cn) ("T3 Code" OR t3code) when:30d',
            hl="zh-CN",
            gl="CN",
            ceid="CN:zh-Hans",
            category="中文社区与实战教程",
            source_prefix="中文社区精选",
            limit=6,
            exclude_linuxdo=True,
        )
    )
    collected.extend(fetch_github_discussions())
    collected.extend(
        fetch_google_news_rss(
            query='("T3 Code" OR t3code) when:14d',
            hl="en-US",
            gl="US",
            ceid="US:en",
            category="英文社区与热议（已译）",
            source_prefix="Google News 英文",
            limit=5,
        )
    )
    collected.extend(fetch_hacker_news())
    collected.extend(fetch_reddit_best_effort())

    unique: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    for item in collected:
        base_t = clean_linuxdo_title(item["title"]) if item["category"] == "Linux.do 热帖" else item["title"]
        norm_title = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", base_t.lower())
        if item["id"] in seen_ids or (norm_title and norm_title in seen_titles):
            continue
        seen_ids.add(item["id"])
        if norm_title:
            seen_titles.add(norm_title)
        unique.append(item)
    return unique


# ================= 历史状态去重 =================


def load_seen(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("seen"), dict):
            return {str(k): str(v) for k, v in data["seen"].items()}
    except Exception as exc:
        log(f"读取 {path} 失败，将重新初始化: {exc}")
    return {}


def save_seen(path: Path, seen: dict[str, str]) -> None:
    cutoff = (datetime.now(BEIJING) - timedelta(days=90)).strftime("%Y-%m-%d")
    pruned = {k: v for k, v in seen.items() if v >= cutoff}
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
        "seen": dict(sorted(pruned.items())),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ================= 双层全量中文翻译 + AI 大白话总结 =================


def translate_text_google(text: str) -> str:
    """免费免 Key 的 Google Translate 兜底接口，保证每一条英文都被翻成中文。"""
    if not text or not needs_zh_translation(text):
        return text
    try:
        url = (
            "https://translate.googleapis.com/translate_a/single?"
            + urllib.parse.urlencode(
                {"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": text}
            )
        )
        raw = http_get(url, timeout=12)
        arr = json.loads(raw)
        translated = "".join(seg[0] for seg in arr[0] if seg and seg[0]).strip()
        if translated:
            translated = translated.replace("T3 代码", "T3 Code").replace("T3代码", "T3 Code")
            return translated
    except Exception as exc:
        log(f"Google 兜底翻译单条失败: {exc}")
    return text


def summarize_and_translate(items: list[dict[str, str]]) -> dict[str, Any] | None:
    """优先用免费 GitHub Models 一次性完成大白话总结 + 全量英文翻译，再用 Google 翻译兜底补齐。"""
    api_key = os.environ.get("LLM_API_KEY", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    base_url = os.environ.get("LLM_BASE_URL", "").strip() or "https://models.github.ai/inference/chat/completions"
    model_candidates = (
        [os.environ["LLM_MODEL"].strip()]
        if os.environ.get("LLM_MODEL", "").strip()
        else ["openai/gpt-4.1-mini", "openai/gpt-4o-mini"]
    )

    ai_result: dict[str, Any] | None = None

    if api_key:
        brief_items = [
            {
                "idx": str(i + 1),
                "category": it["category"],
                "source": it["source"],
                "published": it["published"],
                "title": it["title"],
                "snippet": it["snippet"],
                "url": it["url"],
            }
            for i, it in enumerate(items[:24])
        ]

        system_prompt = (
            "你是用户的私人 AI 编程情报官，专门用通俗易懂的中文大白话整理 T3 Code（pingdotgg/t3code）"
            "社区技巧、Linux.do 热帖、官方版本升级和避坑提醒。严禁编造素材里没有的事实，所有输出必须为顺口中文。"
        )
        user_prompt = (
            "请根据下面抓到的条目，输出严格 JSON（不要 markdown 代码块），格式如下：\n"
            "{\n"
            '  "tldr": "一句话大白话总结今天最值得关注的变化（40字以内）",\n'
            '  "highlights": [\n'
            '    {"title": "大白话中文标题", "why": "2句话讲清这是啥、有什么实用技巧或风险", "url": "原链接", "tag": "Linux.do/技巧/新版本/避坑/讨论"}\n'
            "  ],\n"
            '  "tips_or_warnings": ["如果有值得记下的避坑、风控或封号提醒，写1~2条；没有则空数组"],\n'
            '  "translations": {\n'
            '    "1": {"title_zh": "把该条标题翻译成自然中文", "snippet_zh": "把该条简介翻译成1~2句自然中文（原简介为空则留空字符串）"}\n'
            "  }\n"
            "}\n"
            "重要要求：\n"
            "1. highlights 精选最实用、最有含金量的 4~6 条（优先包含 Linux.do 实战/避坑和官方重要更新）；\n"
            "2. translations 必须覆盖所有非中文条目（用条目里的 idx 作为 key），确保整封邮件看不到英文长句。\n\n"
            f"原始条目：\n{json.dumps(brief_items, ensure_ascii=False)}"
        )

        for model in model_candidates:
            try:
                resp = http_post_json(
                    base_url,
                    {
                        "model": model,
                        "temperature": 0.2,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                    },
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                content = resp["choices"][0]["message"]["content"]
                content = re.sub(r"^```json\s*|\s*```$", "", content.strip())
                parsed = json.loads(content)
                if isinstance(parsed, dict) and isinstance(parsed.get("highlights"), list):
                    ai_result = parsed
                    log(f"AI 总结与翻译成功（模型：{model}，精选 {len(parsed['highlights'])} 条）")
                    break
            except Exception as exc:
                log(f"AI 总结尝试 {model} 失败: {exc}")
    else:
        log("未检测到 LLM_API_KEY 或 GITHUB_TOKEN，跳过 AI 摘要，直接使用免费中文翻译")

    # 应用 AI 翻译结果
    translations = (ai_result or {}).get("translations") or {}
    if isinstance(translations, dict):
        for i, it in enumerate(items, 1):
            tr = translations.get(str(i))
            if isinstance(tr, dict):
                t_zh = clean_text(str(tr.get("title_zh") or ""), 180)
                s_zh = clean_text(str(tr.get("snippet_zh") or ""), 240)
                if t_zh:
                    it["title_zh"] = t_zh
                if s_zh:
                    it["snippet_zh"] = s_zh

    # Layer 2：对任何尚未翻译成中文的英文条目，用免费 Google Translate 兜底逐条翻译
    fallback_count = 0
    for it in items:
        cur_title = it.get("title_zh") or it["title"]
        if needs_zh_translation(cur_title):
            it["title_zh"] = translate_text_google(cur_title)
            it["translated"] = "1"
            fallback_count += 1
        elif it.get("title_zh") and it["title_zh"] != it["title"]:
            it["translated"] = "1"

        cur_snippet = it.get("snippet_zh") or it["snippet"]
        if cur_snippet and needs_zh_translation(cur_snippet):
            it["snippet_zh"] = translate_text_google(cur_snippet)
            it["translated"] = "1"

    if fallback_count:
        log(f"已通过免费翻译兜底将 {fallback_count} 条英文内容全部转为中文")
    return ai_result


# ================= 邮件渲染与发送 =================


def build_email(
    items: list[dict[str, str]],
    ai_summary: dict[str, Any] | None,
    mail_from: str,
    mail_to: str,
    is_test: bool = False,
) -> tuple[EmailMessage, str]:
    now = datetime.now(BEIJING)
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%Y-%m-%d %H:%M")

    prefix = "【测试】" if is_test else ""
    subject = f"{prefix}T3 Code 社区干货早报（含 Linux.do · 全中文）· {date_str}（{len(items)} 条）"

    # ---- 纯文本版本 ----
    text_lines = [subject, "=" * 44]
    if ai_summary:
        if ai_summary.get("tldr"):
            text_lines.append(f"一句话速览：{ai_summary['tldr']}\n")
        if ai_summary.get("highlights"):
            text_lines.append("【AI 精选大白话】")
            for idx, h in enumerate(ai_summary["highlights"], 1):
                text_lines.append(f"{idx}. [{h.get('tag', '干货')}] {h.get('title', '')}")
                text_lines.append(f"   {h.get('why', '')}")
                text_lines.append(f"   链接：{h.get('url', '')}")
            text_lines.append("")
        if ai_summary.get("tips_or_warnings"):
            text_lines.append("【避坑/关注提醒】")
            for tip in ai_summary["tips_or_warnings"]:
                text_lines.append(f"- {tip}")
            text_lines.append("")

    text_lines.append("【全中文分类速览】")
    for it in items:
        title_show = it.get("title_zh") or it["title"]
        snippet_show = it.get("snippet_zh") or it["snippet"]
        pub = f" ({it['published']})" if it["published"] else ""
        text_lines.append(f"- [{it['category']} · {it['source']}{pub}] {title_show}")
        if snippet_show:
            text_lines.append(f"  摘要：{snippet_show}")
        text_lines.append(f"  {it['url']}")
    text_lines.append(f"\n生成时间：{time_str}（北京时间） · GitHub Actions 自动推送（0 元免费）")

    # ---- HTML 版本 ----
    ai_blocks: list[str] = []
    if ai_summary:
        if ai_summary.get("tldr"):
            ai_blocks.append(
                '<div style="background:#eef6ff;border-left:4px solid #2563eb;padding:12px 14px;'
                'border-radius:6px;margin:16px 0;font-size:15px;color:#1e3a8a;">'
                f'<strong>今日一句话：</strong>{html.escape(str(ai_summary["tldr"]))}</div>'
            )
        if ai_summary.get("highlights"):
            cards = []
            for h in ai_summary["highlights"]:
                tag = html.escape(str(h.get("tag") or "干货"))
                title = html.escape(str(h.get("title") or ""))
                why = html.escape(str(h.get("why") or ""))
                url = html.escape(str(h.get("url") or "#"), quote=True)
                cards.append(
                    '<div style="border:1px solid #e5e7eb;border-radius:8px;padding:12px 14px;margin-bottom:10px;background:#fff;">'
                    f'<div style="margin-bottom:6px;"><span style="display:inline-block;background:#111827;color:#fff;'
                    f'font-size:11px;padding:2px 7px;border-radius:999px;margin-right:6px;">{tag}</span>'
                    f'<a href="{url}" style="color:#111827;font-weight:600;text-decoration:none;font-size:15px;">{title}</a></div>'
                    f'<div style="color:#4b5563;font-size:14px;line-height:1.6;">{why}</div>'
                    f'<div style="margin-top:6px;"><a href="{url}" style="color:#2563eb;font-size:12px;text-decoration:none;">查看原文 →</a></div>'
                    "</div>"
                )
            ai_blocks.append(
                '<h3 style="font-size:16px;margin:20px 0 10px;color:#111827;">🔥 AI 精选大白话</h3>'
                + "".join(cards)
            )
        if ai_summary.get("tips_or_warnings"):
            warn_li = "".join(
                f'<li style="margin-bottom:6px;">{html.escape(str(w))}</li>'
                for w in ai_summary["tips_or_warnings"]
            )
            ai_blocks.append(
                '<div style="background:#fff7ed;border:1px solid #fed7aa;border-radius:8px;padding:12px 14px;margin:16px 0;">'
                '<div style="font-weight:600;color:#9a3412;margin-bottom:6px;">⚠️ 避坑 / 重点提醒</div>'
                f'<ul style="margin:0;padding-left:18px;color:#7c2d12;font-size:14px;line-height:1.6;">{warn_li}</ul>'
                "</div>"
            )

    grouped: dict[str, list[dict[str, str]]] = {}
    for it in items:
        grouped.setdefault(it["category"], []).append(it)

    group_blocks: list[str] = []
    for cat, cat_items in grouped.items():
        rows = []
        for it in cat_items:
            title_show = it.get("title_zh") or it["title"]
            snippet_show = it.get("snippet_zh") or it["snippet"]
            pub = f" · {html.escape(it['published'])}" if it["published"] else ""
            tr_badge = (
                '<span style="display:inline-block;background:#ecfdf5;color:#047857;font-size:11px;'
                'padding:1px 6px;border-radius:4px;margin-right:6px;">已译</span>'
                if it.get("translated") == "1"
                else ""
            )
            snippet_html = (
                f'<div style="color:#4b5563;font-size:13px;margin-top:5px;line-height:1.6;">'
                f'{html.escape(snippet_show)}</div>'
                if snippet_show
                else ""
            )
            rows.append(
                '<li style="padding:10px 0;border-bottom:1px solid #f3f4f6;">'
                f'<div>{tr_badge}<a href="{html.escape(it["url"], quote=True)}" style="color:#1d4ed8;font-weight:600;'
                f'text-decoration:none;font-size:14px;line-height:1.5;">{html.escape(title_show)}</a></div>'
                f'<div style="color:#9ca3af;font-size:12px;margin-top:3px;">{html.escape(it["source"])}{pub}</div>'
                f"{snippet_html}</li>"
            )
        group_blocks.append(
            f'<h3 style="font-size:15px;margin:22px 0 8px;color:#111827;border-bottom:2px solid #e5e7eb;padding-bottom:4px;">'
            f'{html.escape(cat)}（{len(cat_items)}）</h3>'
            f'<ul style="list-style:none;margin:0;padding:0;">{"".join(rows)}</ul>'
        )

    html_body = (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(subject)}</title></head>"
        '<body style="margin:0;padding:16px;background:#f9fafb;font-family:-apple-system,BlinkMacSystemFont,'
        '\'Segoe UI\',\'PingFang SC\',\'Microsoft YaHei\',sans-serif;color:#1f2937;">'
        '<div style="max-width:680px;margin:0 auto;background:#ffffff;border-radius:12px;'
        'padding:22px 20px;box-shadow:0 1px 3px rgba(0,0,0,0.06);">'
        f'<div style="font-size:12px;color:#6b7280;margin-bottom:4px;">T3 Code 社区情报早报（全中文版） · {date_str}</div>'
        f'<h2 style="margin:0 0 8px;font-size:20px;color:#111827;">{prefix}为你整理了 {len(items)} 条新技巧与社区动态</h2>'
        '<div style="font-size:13px;color:#6b7280;margin-bottom:12px;">'
        '已收录：Linux.do 专栏、GitHub 版本与讨论、中文社区（知乎 / V2EX / 掘金）、海外社区（已全部翻译成中文）</div>'
        + "".join(ai_blocks)
        + "".join(group_blocks)
        + f'<div style="margin-top:24px;padding-top:12px;border-top:1px solid #e5e7eb;font-size:12px;color:#9ca3af;">'
        f"自动推送时间：{time_str}（北京时间） · 运行于 GitHub Actions（0 元免费）</div>"
        "</div></body></html>"
    )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = mail_from
    msg["To"] = mail_to
    msg.set_content("\n".join(text_lines))
    msg.add_alternative(html_body, subtype="html")
    return msg, html_body


def send_email(msg: EmailMessage, mail_from: str) -> None:
    password = os.environ.get("SMTP_PASSWORD", "").strip()
    if not password:
        raise RuntimeError("未配置 SMTP_PASSWORD（QQ 邮箱 SMTP 授权码）")
    smtp_host = os.environ.get("SMTP_HOST", DEFAULT_SMTP_HOST).strip() or DEFAULT_SMTP_HOST
    smtp_port = int(os.environ.get("SMTP_PORT", str(DEFAULT_SMTP_PORT)).strip() or DEFAULT_SMTP_PORT)

    with smtplib.SMTP_SSL(
        smtp_host, smtp_port, context=ssl.create_default_context(), timeout=30
    ) as smtp:
        smtp.login(mail_from, password)
        refused = smtp.send_message(msg)
        if refused:
            raise RuntimeError(f"SMTP 拒绝收件人: {refused}")
    log(f"✅ 邮件已成功发送至 {msg['To']}（通过 {smtp_host}:{smtp_port}）")


# ================= 主入口 =================


def select_balanced_items(items: list[dict[str, str]], max_items: int) -> list[dict[str, str]]:
    """按分类均衡挑选条目，确保 Linux.do 与官方更新始终排在前排。"""
    quotas = [
        ("官方版本更新", 2),
        ("Linux.do 热帖", 6),
        ("中文社区与实战教程", 5),
        ("GitHub 官方讨论", 4),
        ("英文社区与热议（已译）", 3),
    ]
    buckets: dict[str, list[dict[str, str]]] = {}
    for it in items:
        buckets.setdefault(it["category"], []).append(it)

    picked: list[dict[str, str]] = []
    picked_ids: set[str] = set()
    for cat, cap in quotas:
        for it in buckets.get(cat, [])[:cap]:
            if it["id"] not in picked_ids and len(picked) < max_items:
                picked.append(it)
                picked_ids.add(it["id"])

    if len(picked) < max_items:
        for it in items:
            if it["id"] not in picked_ids and len(picked) < max_items:
                picked.append(it)
                picked_ids.add(it["id"])
    return picked


def main() -> int:
    parser = argparse.ArgumentParser(description="T3 Code 社区技巧每日邮箱汇总（全中文版）")
    parser.add_argument("--force", action="store_true", help="忽略历史去重，强制发送一份最新汇总")
    parser.add_argument("--dry-run", action="store_true", help="只抓取与渲染预览，不发邮件也不写 state")
    parser.add_argument("--preview-html", type=str, default="", help="将渲染好的 HTML 写入指定文件路径")
    parser.add_argument("--max-items", type=int, default=20, help="单封邮件最多包含的条目数")
    args = parser.parse_args()

    force = args.force or os.environ.get("FORCE_SEND", "").lower() in ("1", "true", "yes")
    dry_run = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")

    mail_to = os.environ.get("MAIL_TO", "").strip() or DEFAULT_MAIL
    mail_from = os.environ.get("MAIL_FROM", "").strip() or mail_to

    log("开始抓取 T3 Code 全网最新技巧与社区动态（含 Linux.do）...")
    all_items = collect_all_items()
    log(f"本轮去重后共抓到 {len(all_items)} 条相关内容")

    seen = load_seen(STATE_PATH)
    new_items = [it for it in all_items if it["id"] not in seen]

    if not new_items:
        if force and all_items:
            log("无全新条目，但开启了强制发送模式，将选取最新内容生成测试早报")
            target_items = select_balanced_items(all_items, args.max_items)
        else:
            log("⏭️ 今日无新的 T3 Code 技巧或更新，按设置不打扰，结束运行")
            return 0
    else:
        log(f"发现 {len(new_items)} 条全新内容（均衡精选上限 {args.max_items} 条）")
        target_items = select_balanced_items(new_items, args.max_items)

    ai_summary = summarize_and_translate(target_items)
    msg, html_body = build_email(
        target_items,
        ai_summary=ai_summary,
        mail_from=mail_from,
        mail_to=mail_to,
        is_test=force,
    )

    if args.preview_html:
        preview_path = Path(args.preview_html)
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.write_text(html_body, encoding="utf-8")
        log(f"已导出邮件 HTML 预览：{preview_path}")

    if dry_run:
        log("🧪 Dry-run 模式完成：未发送邮件，未修改 state/seen.json")
        return 0

    send_email(msg, mail_from=mail_from)

    today = datetime.now(BEIJING).strftime("%Y-%m-%d")
    for it in target_items:
        seen[it["id"]] = today
    save_seen(STATE_PATH, seen)
    log(f"已更新去重记录：{STATE_PATH}（当前累计 {len(seen)} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
