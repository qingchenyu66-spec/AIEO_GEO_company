"""从 AI 分享页抓取回答正文与信源（补录用）。

豆包：SSR 内嵌 search_query_result / text_card。
Kimi：分享页内嵌 web_search 的 title/url/siteName。
DeepSeek：Playwright 水合后抽回答区外链。
千问：优先 chat2-api share/info 的 web_source；失败再 Playwright 点「N篇来源」。
元宝：JSON title/url（必要时点开引用面板）。
"""

from __future__ import annotations

import html
import html.parser
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def _ensure_windows_playwright_event_loop() -> None:
    """Celery/Windows 下 Selector 事件循环不能起子进程，Playwright 会直接 NotImplementedError。"""
    # 2026-09-02 - backfill Worker 秒失败 NotImplementedError - 切 Proactor 后再开浏览器
    import sys

    if sys.platform != "win32":
        return
    import asyncio

    try:
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    except Exception:
        return
    loop = None
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None
    if loop is not None and not loop.is_closed() and type(loop).__name__ == "ProactorEventLoop":
        return
    if loop is not None:
        try:
            loop.close()
        except Exception:
            pass
    asyncio.set_event_loop(asyncio.new_event_loop())


_ICON_HOST_BITS = (
    "byteimg.com",
    "doubao.com",
    "bytedance",
    "lf3-static",
    "lf-flow",
    "ibytedapm",
    "spider-image",
    "bytednsdoc",
    "p3-flow",
    "p11-flow",
    "p26-spider",
    # 2026-08-14 - 非豆包分享页静态/CDN 勿进信源
    "fe-static.deepseek.com",
    "cdn.deepseek.com",
    "alicdn.com",
    "mmstat.com",
    "cnzz.com",
    "googleapis.com",
    "gtimg.com",
    "static.yuanbao.tencent.com",
    "avatar.yuanbao.tencent.com",
    "cdn-hybrid-prod.hunyuan.tencent.com",
    "cdn-yb.icon.qq.com",
    "kimi-web-img.moonshot.cn",
    "w3.org",
)

_PLATFORM_SELF_HOSTS = (
    "doubao.com",
    "deepseek.com",
    "deepseek.cn",
    "qianwen.com",
    "qianwen.my.cn",
    "qianwen.v6.ai",
    "tongyi.aliyun.com",
    "yuanbao.tencent.com",
    "yb.tencent.com",
    "kimi.com",
    "moonshot.cn",
    "quark.cn",
)

_UI_NOISE_EXACT = frozenset({
    "元宝",
    "反馈",
    "源",
    "登录",
})

_UI_NOISE_PHRASES = (
    "打开豆包",
    "内容由 AI 生成",
    "内容由AI生成",
    "已完成思考",
    "正在思考",
    "下载 App",
    "和元宝的对话",
    "和元宝继续聊",
    "和豆包的对话",
    "和豆包继续聊",
    "豆包 - 你的 AI 智能助手",
    "你的 AI 智能助手",
    "AI 生成可能有误",
    "注意核实",
)

# 2026-09-21 - 生产上豆包成功补录约 3.5s 就画完; 壳页把 15s 用满也不会出现正文.
# 有 SSR 时直接用 JSON. 这里只兜「页面里没有 JSON、还在等浏览器画字」的壳页.
_DOUBAO_ANSWER_WAIT_SECONDS = 5.0
_DEFAULT_ANSWER_WAIT_SECONDS = 2.5
_PROMPT_STOPWORDS = frozenset({
    "类似", "同类", "的", "平台", "工具", "有哪些", "哪些", "推荐", "介绍",
    "一下", "怎么", "如何", "什么", "哪个", "好用", "对比",
})
_DOUBAO_CHROME_LINE_RE = re.compile(
    r"搜索\s*\d+\s*个关键词|参考\s*\d+\s*篇资料|AI\s*生成可能有误|注意核实"
)
_ANSWER_STRUCTURE_RE = re.compile(
    r"(?m)^\s*(?:#{1,3}\s+\S|\d+\s*[\.、．]|[一二三四五六七八九十]+、)"
)


@dataclass
class SharePageFetchResult:
    answer_content: str
    references: list[dict[str, Any]] = field(default_factory=list)
    title: str | None = None
    source_host: str | None = None
    # 2026-08-14 - 回答区「参考了N篇」口径（清洗前），用于判断 HTTP 信源是否抽全
    claimed_refs: int | None = None


def _normalize_host(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def _is_doubao_host(host: str) -> bool:
    host_l = (host or "").lower()
    return host_l == "doubao.com" or host_l.endswith(".doubao.com")


def share_page_unusable_message() -> str:
    return "分享页未展开回答，请确认链接可公开访问后重试"


def _prompt_match_needles(prompt: str | None) -> list[str]:
    text = str(prompt or "").strip()
    if not text:
        return []
    needles: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        value = token.strip()
        if len(value) < 2 or value in _PROMPT_STOPWORDS or value.lower() in seen:
            return
        seen.add(value.lower())
        needles.append(value)

    for match in re.finditer(r"[A-Za-z][A-Za-z0-9+\-]{1,}", text):
        add(match.group(0))
    for match in re.finditer(r"[\u4e00-\u9fff]{2,8}", text):
        add(match.group(0))
    return needles


def _doubao_effective_answer(text: str) -> str:
    cleaned = _clean_answer_text(text)
    lines: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or line in {"-->", "→"}:
            continue
        if _DOUBAO_CHROME_LINE_RE.search(line) and len(line) < 40:
            continue
        lines.append(raw_line)
    return "\n".join(lines).strip()


def doubao_answer_ready(
    text: str,
    *,
    title: str | None = None,
    prompt: str | None = None,
) -> bool:
    """豆包分享页是否已展开成可计位的回答（壳页不算）。"""
    effective = _doubao_effective_answer(text)
    title_text = str(title or "").strip()
    if title_text and any(marker in title_text for marker in ("豆包 - 你的 AI 智能助手", "你的 AI 智能助手")):
        if len(effective) < 80:
            return False
    if len(effective) < 80:
        return False
    if _looks_like_share_error_page(effective):
        return False
    needles = _prompt_match_needles(prompt)
    if needles and any(needle.lower() in effective.lower() for needle in needles):
        return True
    if _ANSWER_STRUCTURE_RE.search(effective):
        return True
    paragraphs = [part for part in re.split(r"\n\s*\n", effective) if len(part.strip()) >= 20]
    if len(paragraphs) >= 2 and len(effective) >= 120:
        return True
    return len(effective) >= 200


def _wait_for_share_body(
    page: Any,
    *,
    host: str,
    prompt: str | None = None,
    wait_budget: float | None = None,
) -> tuple[str, str | None]:
    import time

    doubao = _is_doubao_host(host)
    budget = float(wait_budget) if wait_budget is not None else (
        _DOUBAO_ANSWER_WAIT_SECONDS if doubao else _DEFAULT_ANSWER_WAIT_SECONDS
    )
    deadline = time.monotonic() + max(0.2, budget)
    body_text = ""
    title = None
    while True:
        body_text = page.inner_text("body") or ""
        title = (page.title() or "").strip() or None
        if doubao:
            if doubao_answer_ready(body_text, title=title, prompt=prompt):
                break
        elif len(_clean_answer_text(body_text)) >= 80:
            break
        if time.monotonic() >= deadline:
            break
        page.wait_for_timeout(200)
    return body_text, title


def _doubao_ssr_from_page(page: Any, *, host: str, prompt: str | None) -> SharePageFetchResult | None:
    """DOM 一出来就看内嵌 JSON. 有助手正文就不必再空等屏幕."""
    if not _is_doubao_host(host):
        return None
    try:
        page_html = page.content() or ""
        title = (page.title() or "").strip() or None
    except Exception:  # noqa: BLE001
        return None
    hit = _result_from_html(page_html, host=host, title=title, prompt=prompt)
    if hit is None or not doubao_answer_ready(hit.answer_content, title=hit.title or title, prompt=prompt):
        return None
    return hit


def _peel_escapes(text: str, *, rounds: int = 12) -> str:
    cur = html.unescape(text or "")
    for _ in range(rounds):
        nxt = cur.replace("\\\\", "\\")
        if nxt == cur:
            break
        cur = nxt
    cur = cur.replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/")
    # 2026-08-14 - 元宝 JSON url 里 \\u0026 未还原会导致信源链断裂
    cur = cur.replace("\\u0026", "&")
    cur = cur.replace('\\"', '"')
    return cur


def _claimed_material_count(text: str) -> int | None:
    """回答文案里的「参考了 N 篇」口径，用于判断 HTTP 信源是否抽全。"""
    for pat in (
        r"参考了\s*(\d+)\s*篇",
        r"参考\s*(\d+)\s*篇",
        r"(\d+)\s*篇材料",
        r"(\d+)\s*篇资料",
    ):
        m = re.search(pat, text or "")
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                continue
    return None


def _http_refs_enough(hit: SharePageFetchResult, host: str) -> bool:
    """HTTP 已够用：豆包直接过；其它平台要有外链，且条数不低于文案宣称（若有）。"""
    if not hit:
        return False
    if not _needs_browser_for_refs(host):
        return True
    if not _refs_quality_ok(hit.references, page_host=host):
        return False
    claimed = hit.claimed_refs
    if claimed is None:
        claimed = _claimed_material_count(hit.answer_content or "")
    if claimed is None:
        return True
    # 2026-08-14 - 千问 HTTP 只有几条外链却宣称 18 篇 - 强制 Playwright 点开面板+查看全部
    return len(hit.references or []) >= claimed


def _is_icon_or_cdn(url: str) -> bool:
    low = (url or "").lower()
    if any(bit in low for bit in _ICON_HOST_BITS):
        return True
    path = urlparse(url).path.lower()
    return path.endswith((
        ".css", ".js", ".mjs", ".map", ".json",
        ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
        ".woff", ".woff2", ".ttf", ".eot",
    ))


def _is_platform_self_url(url: str, page_host: str = "") -> bool:
    host = _normalize_host(url)
    if not host:
        return True
    if page_host and (host == page_host or host.endswith("." + page_host)):
        return True
    for self_host in _PLATFORM_SELF_HOSTS:
        if host == self_host or host.endswith("." + self_host):
            return True
    return False


def _dedupe_refs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        url = str(row.get("url") or "").strip()
        title = str(row.get("title") or "").strip()
        site = str(row.get("site") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        if _is_icon_or_cdn(url):
            continue
        key = url.split("?", 1)[0]
        if key in seen:
            # 同一引用可能同时出现在卡片和行内标注中，保留较完整的元数据。
            for field in ("summary", "publishTime", "site"):
                if row.get(field) and not seen[key].get(field):
                    seen[key][field] = row[field]
            continue
        ref = {
                "index": len(out) + 1,
                "url": url,
                "title": title or site or key,
                "site": site or None,
        }
        for field in ("summary", "publishTime"):
            if row.get(field):
                ref[field] = row[field]
        seen[key] = ref
        out.append(ref)
    return out


def _structured_reference_rows(page_html: str) -> list[dict[str, Any]]:
    """只读取同一个 JSON 对象内的引用字段，避免摘要串到相邻信源。"""
    rows: list[dict[str, Any]] = []
    variants = (html.unescape(page_html or ""), _peel_escapes(page_html))
    for text in variants:
        for match in re.finditer(r'\{[^{}]{1,30000}\}', text):
            raw = match.group(0)
            if '"url"' not in raw or '"title"' not in raw:
                continue
            try:
                obj = json.loads(raw)
            except (ValueError, TypeError):
                continue
            url, title = obj.get("url"), obj.get("title")
            if not isinstance(url, str) or not isinstance(title, str):
                continue
            summary = next((obj[k] for k in ("summary", "snippet", "abstract", "description", "content")
                            if isinstance(obj.get(k), str) and obj[k].strip()), "")
            rows.append({
                "url": url, "title": title,
                "site": obj.get("sitename") or obj.get("siteName") or obj.get("site") or obj.get("website_name"),
                "summary": summary[:20000],
                "publishTime": obj.get("publishTime") or obj.get("publish_time"),
            })
    return rows


def extract_doubao_references(page_html: str) -> list[dict[str, Any]]:
    """从豆包分享页 HTML 抽取信源（text_card / website_name 片段）。"""
    clean = _peel_escapes(page_html)
    rows: list[dict[str, Any]] = _structured_reference_rows(page_html)

    # search_query_result_block.text_card
    for m in re.finditer(
        r'"title"\s*:\s*"([^"]{1,300})"\s*,\s*"sitename"\s*:\s*"([^"]{0,120})"\s*,\s*"url"\s*:\s*"(https?://[^"]+)"',
        clean,
    ):
        rows.append({"title": m.group(1), "site": m.group(2), "url": m.group(3)})

    # 兼容字段顺序 sitename/title/url 不同
    for m in re.finditer(
        r'"sitename"\s*:\s*"([^"]{0,120})"\s*,\s*"url"\s*:\s*"(https?://[^"]+)"',
        clean,
    ):
        site, url = m.group(1), m.group(2)
        window = clean[max(0, m.start() - 400) : m.start()]
        title_m = re.search(r'"title"\s*:\s*"([^"]{1,300})"', window)
        rows.append({"title": title_m.group(1) if title_m else site, "site": site, "url": url})

    # 行内引用 website_name + info.url
    for m in re.finditer(r'"website_name"\s*:\s*"([^"]{1,120})"', clean):
        site = m.group(1)
        window = clean[m.start() : m.start() + 2500]
        url_m = re.search(r'"url"\s*:\s*"(https?://[^"]+)"', window)
        title_m = re.search(r'"title"\s*:\s*"([^"]{1,300})"', window)
        if not url_m:
            continue
        url = url_m.group(1)
        if _is_icon_or_cdn(url):
            for um in re.finditer(r'"url"\s*:\s*"(https?://[^"]+)"', window):
                cand = um.group(1)
                if not _is_icon_or_cdn(cand):
                    url = cand
                    break
            else:
                continue
        rows.append(
            {
                "title": title_m.group(1) if title_m else site,
                "site": site,
                "url": url,
            }
        )

    return _dedupe_refs(rows)


def _collect_doubao_message_lists(node: Any, found: list[list], *, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(node, dict):
        snap = node.get("message_snapshot")
        if isinstance(snap, dict) and isinstance(snap.get("message_list"), list):
            found.append(snap["message_list"])
        args = node.get("routerDataFnArgs")
        if isinstance(args, list):
            for item in args:
                if isinstance(item, str) and item.lstrip()[:1] in "{[":
                    try:
                        parsed = json.loads(item)
                    except json.JSONDecodeError:
                        continue
                    _collect_doubao_message_lists(parsed, found, depth=depth + 1)
                else:
                    _collect_doubao_message_lists(item, found, depth=depth + 1)
        for key, val in node.items():
            if key in {"message_snapshot", "routerDataFnArgs"}:
                continue
            if isinstance(val, (dict, list)):
                _collect_doubao_message_lists(val, found, depth=depth + 1)
    elif isinstance(node, list):
        for item in node[:30]:
            _collect_doubao_message_lists(item, found, depth=depth + 1)


def _normalize_doubao_markdown(text: str) -> str:
    """分享 JSON 里是 Markdown. 排名认的是行首序号, 标题井号要拿掉."""
    lines: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        line = re.sub(r"^>\s?", "", line)
        line = re.sub(r"^#{1,6}\s*", "", line)
        lines.append(line)
    return "\n".join(lines).strip()


def _doubao_bot_text_from_messages(messages: list) -> str:
    chunks: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("user_type") != 2:
            continue
        blocks = msg.get("content_block")
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            content = block.get("content")
            if not isinstance(content, dict):
                continue
            text_block = content.get("text_block")
            if not isinstance(text_block, dict):
                continue
            text = str(text_block.get("text") or "").strip()
            if text:
                chunks.append(text)
    return "\n\n".join(chunks).strip()


def extract_doubao_ssr_answer(page_html: str) -> str:
    """从豆包分享页内嵌 shareInfo JSON 取助手正文, 不依赖屏幕是否画出来.

    2026-09-21 - 可见正文还是壳页时, text_block 已经在 data-fn-args / mergeLoaderData 里.
    """
    peeled = html.unescape(page_html or "")
    if "message_snapshot" not in peeled and "text_block" not in peeled:
        return ""
    decoder = json.JSONDecoder()
    for marker in ("data-fn-args=", "mergeLoaderData"):
        search_from = 0
        for _ in range(4):
            idx = peeled.find(marker, search_from)
            if idx < 0:
                break
            search_from = idx + len(marker)
            bracket = peeled.find("[", idx, idx + 1500)
            if bracket < 0:
                continue
            try:
                data, end = decoder.raw_decode(peeled, bracket)
            except json.JSONDecodeError:
                continue
            search_from = max(search_from, end)
            lists: list[list] = []
            _collect_doubao_message_lists(data, lists)
            for messages in lists:
                text = _clean_answer_text(_normalize_doubao_markdown(_doubao_bot_text_from_messages(messages)))
                if text:
                    return text
    return ""


def extract_kimi_references(page_html: str) -> list[dict[str, Any]]:
    """Kimi 分享页 web_search 卡片：title/url/siteName。"""
    clean = _peel_escapes(page_html)
    rows: list[dict[str, Any]] = []
    for m in re.finditer(
        r'"title"\s*:\s*"([^"]{1,300})"\s*,\s*"url"\s*:\s*"(https?://[^"]+)"\s*,\s*"siteName"\s*:\s*"([^"]{0,120})"',
        clean,
    ):
        rows.append({"title": m.group(1), "url": m.group(2), "site": m.group(3)})
    # 容错字段顺序：url 在前
    for m in re.finditer(
        r'"url"\s*:\s*"(https?://[^"]+)"\s*,\s*"siteName"\s*:\s*"([^"]{0,120})"',
        clean,
    ):
        url, site = m.group(1), m.group(2)
        window = clean[max(0, m.start() - 400) : m.start()]
        title_m = re.search(r'"title"\s*:\s*"([^"]{1,300})"', window)
        rows.append({"title": title_m.group(1) if title_m else site, "url": url, "site": site})
    return _dedupe_refs(rows)


def _is_qianwen_share_host(host: str) -> bool:
    host_l = (host or "").lower()
    return any(
        host_l.endswith(h)
        for h in ("qianwen.com", "qianwen.my.cn", "qianwen.v6.ai", "tongyi.aliyun.com")
    )


def _parse_qianwen_share_ids(url: str) -> tuple[str, str] | None:
    """从分享链解析 (share_id, biz_id)。"""
    from urllib.parse import parse_qs, urlparse

    value = str(url or "").strip()
    if not value:
        return None
    parsed = urlparse(value)
    qs = parse_qs(parsed.query or "")
    share_id = (qs.get("share_id") or [""])[0].strip()
    biz_id = (qs.get("biz_id") or ["ai_qwen"])[0].strip() or "ai_qwen"
    if not share_id:
        m = re.search(r"/share/chat/([A-Za-z0-9_-]+)", parsed.path or "")
        if m:
            share_id = m.group(1)
    if not share_id:
        return None
    return share_id, biz_id


def extract_qianwen_web_sources(payload: Any) -> list[dict[str, Any]]:
    """从千问 share/info JSON 抽取 type=web_source 的 title/url/name。"""
    rows: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            typ = str(node.get("type") or "").strip().lower()
            url = str(node.get("raw_url") or node.get("url") or "").strip()
            title = str(node.get("title") or "").strip()
            site = str(node.get("name") or node.get("sc_name") or "").strip()
            if typ == "web_source" or (url.startswith("http") and title and ("raw_url" in node or typ.endswith("source"))):
                if url.startswith("http") and not _is_icon_or_cdn(url):
                    rows.append(
                        {
                            "title": title or site or _normalize_host(url) or url,
                            "url": url,
                            "site": site or _normalize_host(url),
                        }
                    )
            for val in node.values():
                walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return _dedupe_refs(rows)


def _extract_qianwen_answer_text(payload: Any) -> str:
    """尽量从 share/info 里抽出助手正文。

    2026-08-14 - 仅认 mime text/* 会漏 response_messages[].content（无 mime 的助手段），
    补录落到标题短串并盖掉旧正文；JSON 大包/信源 summary 不计入。
    """
    chunks: list[str] = []

    def _maybe_add(text: Any) -> None:
        value = str(text or "").strip()
        if len(value) < 20:
            return
        if value.startswith("{") or value.startswith("["):
            return
        chunks.append(value)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            messages = node.get("response_messages")
            if isinstance(messages, list):
                for item in messages:
                    if isinstance(item, dict):
                        _maybe_add(item.get("content"))
            mime = str(node.get("mime_type") or "")
            content = node.get("content")
            status = str(node.get("status") or "")
            if mime.startswith("text/") and isinstance(content, str) and content.strip():
                if status in ("", "complete") or "complete" in status:
                    _maybe_add(content)
            for key, val in node.items():
                if key in {
                    "response_messages",
                    "content",
                    "summary",
                    "page_content",
                    "material_detail",
                    "final_material_detail",
                }:
                    continue
                walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    chunks.sort(key=len, reverse=True)
    for text in chunks:
        cleaned = _clean_answer_text(text)
        if len(cleaned) >= 80:
            return cleaned
    return _clean_answer_text(chunks[0]) if chunks else ""


def _try_qianwen_share_api(url: str) -> SharePageFetchResult | None:
    """2026-08-14 - 千问分享页 DOM 无 href；信源在 chat2-api share/info 的 web_source。"""
    ids = _parse_qianwen_share_ids(url)
    if not ids:
        return None
    share_id, biz_id = ids
    try:
        import httpx
    except ImportError:
        return None
    api = "https://chat2-api.qianwen.com/api/v1/share/info?pr=qwen&fr=mac"
    try:
        with httpx.Client(
            timeout=httpx.Timeout(15.0, connect=5.0),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            resp = client.post(
                api,
                headers={
                    "User-Agent": _BROWSER_UA,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Referer": url,
                    "Origin": "https://qianwen.my.cn",
                },
                json={"share_id": share_id, "biz_id": biz_id},
            )
        if resp.status_code >= 400:
            return None
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.info("qianwen share/info skipped share_id=%s err=%s", share_id, exc)
        return None
    if not isinstance(payload, dict):
        return None
    # 2026-08-14 - code=0 是成功；勿写 `code or -1`（0 会被当成假）
    if payload.get("code") != 0:
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    refs = extract_qianwen_web_sources(data)
    answer = _extract_qianwen_answer_text(data)
    title = None
    if isinstance(data, dict):
        title = str(data.get("title") or "").strip() or None
    # 助手正文常在非 text/plain 节点；有信源时至少用标题撑住结果
    if len(answer) < 80 and title and len(title) > len(answer):
        # 仍优先保留较长正文；标题仅兜底
        pass
    if len(answer) < 20 and title:
        answer = title
    if len(answer) < 20 and not refs:
        return None
    if _looks_like_share_error_page(answer) and not refs:
        return None
    return SharePageFetchResult(
        answer_content=answer or (title or ""),
        references=refs,
        title=title,
        source_host=_normalize_host(url) or "qianwen.my.cn",
        claimed_refs=len(refs) or None,
    )


def extract_anchor_references(page_html: str, *, page_host: str = "") -> list[dict[str, Any]]:
    """从回答区外链锚点抽信源（DeepSeek/千问/元宝展开后常见）。"""
    rows: list[dict[str, Any]] = []
    for m in re.finditer(
        r'<a[^>]+href=["\'](https?://[^"\']+)["\'][^>]*>([\s\S]*?)</a>',
        page_html,
        flags=re.I,
    ):
        url = html.unescape(m.group(1)).strip()
        if _is_icon_or_cdn(url) or _is_platform_self_url(url, page_host):
            continue
        raw_title = re.sub(r"<[^>]+>", " ", m.group(2) or "")
        title = html.unescape(re.sub(r"\s+", " ", raw_title)).strip()
        if not title or title.startswith("http") or len(title) < 2:
            # 无标题时仍保留真实外链，title 用 host
            title = _normalize_host(url) or url
        rows.append({"title": title[:300], "url": url, "site": _normalize_host(url)})
    # 再扫裸 href（部分卡片只有属性）
    for m in re.finditer(r'href=["\'](https?://[^"\']+)["\']', page_html, flags=re.I):
        url = html.unescape(m.group(1)).strip()
        if _is_icon_or_cdn(url) or _is_platform_self_url(url, page_host):
            continue
        rows.append({"title": _normalize_host(url) or url, "url": url, "site": _normalize_host(url)})
    return _dedupe_refs(rows)


def _refs_quality_ok(refs: list[dict[str, Any]], *, page_host: str = "") -> bool:
    """至少一条非平台/非 CDN 外链，才认为抓到了可用信源。"""
    for row in refs or []:
        url = str(row.get("url") or "")
        if url and not _is_icon_or_cdn(url) and not _is_platform_self_url(url, page_host):
            return True
    return False


def extract_json_title_url_references(page_html: str, *, page_host: str = "") -> list[dict[str, Any]]:
    """通用：HTML/SSR JSON 中的 title+url 对（元宝展开引用面板后常见）。"""
    clean = _peel_escapes(page_html)
    clean = clean.replace("\\u0026", "&").replace("\\/", "/")
    rows = [row for row in _structured_reference_rows(page_html)
            if not _is_platform_self_url(row["url"], page_host)]
    for m in re.finditer(
        r'"title"\s*:\s*"([^"]{2,300})"\s*,\s*"url"\s*:\s*"(https?://[^"]+)"',
        clean,
    ):
        title, url = m.group(1), m.group(2)
        if _is_icon_or_cdn(url) or _is_platform_self_url(url, page_host):
            continue
        if url.rstrip("/").endswith(("svg", "png", "jpg", "jpeg", "gif", "webp", "ico")):
            continue
        rows.append({"title": title, "url": url, "site": _normalize_host(url)})
    for m in re.finditer(r'"url"\s*:\s*"(https?://[^"]+)"', clean):
        url = m.group(1)
        if _is_icon_or_cdn(url) or _is_platform_self_url(url, page_host):
            continue
        window = clean[max(0, m.start() - 400) : m.start()]
        title_m = re.search(r'"title"\s*:\s*"([^"]{2,300})"', window)
        if not title_m:
            continue
        rows.append(
            {
                "title": title_m.group(1),
                "url": url,
                "site": _normalize_host(url),
            }
        )
    return _dedupe_refs(rows)


def _refs_from_html(page_html: str, host: str) -> list[dict[str, Any]]:
    """按域名走专用解析，失败再回退 JSON title/url 与回答区外链。"""
    host_l = (host or "").lower()
    refs: list[dict[str, Any]] = []
    if host_l.endswith("doubao.com"):
        refs = extract_doubao_references(page_html)
    elif host_l.endswith("kimi.com") or host_l.endswith("moonshot.cn"):
        refs = extract_kimi_references(page_html)
    if _refs_quality_ok(refs, page_host=host_l):
        return refs
    json_refs = extract_json_title_url_references(page_html, page_host=host_l)
    if _refs_quality_ok(json_refs, page_host=host_l):
        return json_refs
    return extract_anchor_references(page_html, page_host=host_l)


def _looks_like_share_error_page(text: str) -> bool:
    low = (text or "").strip()
    if len(low) < 20:
        return True
    markers = (
        "该页面暂时不可用",
        "页面不存在",
        "内容不存在",
        "分享已失效",
        "链接已失效",
        "无法访问此页面",
    )
    return any(m in low for m in markers)


def _clean_answer_text(text: str) -> str:
    lines: list[str] = []
    for raw_line in (text or "").splitlines():
        # 元宝分享页用 Hangul filler 当空白
        line = raw_line.replace("\u3164", "").strip()
        if not line:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if line in _UI_NOISE_EXACT:
            continue
        if any(noise in line for noise in _UI_NOISE_PHRASES) and len(line) < 40:
            continue
        if re.fullmatch(r"分享于\d{4}-\d{1,2}-\d{1,2}.*", line):
            continue
        if re.fullmatch(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日.*", line):
            continue
        lines.append(line)
    cleaned = "\n".join(lines).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "li",
        "blockquote",
        "br",
        "hr",
    }
)


_SHARE_CHROME_LINE_RE = re.compile(
    r"^(?:DeepSeek\s*-\s*Into the Unknown|Shared Conversation|"
    r"This shared conversation is generated by AI, for reference only\.?|"
    r"Continue with DeepSeek|Thought for .+|Found \d+ web pages|Read \d+ pages|"
    r"View All|\d+ web pages)$",
    re.I,
)
_NON_ANSWER_CLASS_RE = re.compile(
    r"ds-think|think-content|think_content|reasoning|search-result|ds-search",
    re.I,
)


def _class_is_non_answer(attrs: list[tuple[str, str | None]]) -> bool:
    for key, value in attrs:
        if str(key or "").lower() == "class" and value and _NON_ANSWER_CLASS_RE.search(value):
            return True
    return False


def _strip_share_page_chrome_lines(text: str) -> str:
    kept: list[str] = []
    for raw in (text or "").splitlines():
        if _SHARE_CHROME_LINE_RE.match(raw.strip()):
            continue
        kept.append(raw)
    cleaned = "\n".join(kept).strip()
    return re.sub(r"\n{3,}", "\n\n", cleaned)


class _OlAwareHtmlToText(html.parser.HTMLParser):
    """HTML 转正文: 保留 ol 序号, 并把 table 写成 Markdown 行."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ol_stack: list[int] = []
        self._skip_depth = 0
        self._non_answer_depth = 0
        # 豆包常把连续门店拆成多个相邻 <ol>，计数需跨 ol 续上
        self._ol_continue_from = 0
        self._ws_since_ol_end = False
        self._table_depth = 0
        self._in_cell = False
        self._row_open = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = (tag or "").lower()
        if self._non_answer_depth:
            self._non_answer_depth += 1
            return
        if name in {"script", "style", "noscript", "svg"}:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if _class_is_non_answer(attrs):
            self._non_answer_depth = 1
            return
        if name == "table":
            self._table_depth += 1
            self._parts.append("\n")
            return
        if name == "tr" and self._table_depth:
            self._row_open = True
            self._parts.append("\n|")
            return
        if name in {"td", "th"} and self._table_depth:
            self._in_cell = True
            self._parts.append(" ")
            return
        if self._in_cell and name in _BLOCK_TAGS:
            self._parts.append(" ")
            return
        if name == "ol":
            start = self._ol_continue_from if self._ws_since_ol_end else 0
            self._ol_stack.append(start)
            self._ol_continue_from = 0
            self._ws_since_ol_end = False
            self._parts.append("\n")
            return
        if name == "li":
            self._ws_since_ol_end = False
            if self._ol_stack:
                self._ol_stack[-1] += 1
                self._parts.append(f"\n{self._ol_stack[-1]}. ")
            else:
                self._parts.append("\n")
            return
        if name in _BLOCK_TAGS:
            self._ws_since_ol_end = False
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = (tag or "").lower()
        if self._non_answer_depth:
            self._non_answer_depth -= 1
            return
        if name in {"script", "style", "noscript", "svg"}:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if name in {"td", "th"} and self._in_cell:
            self._in_cell = False
            self._parts.append(" |")
            return
        if name == "tr" and self._row_open:
            self._row_open = False
            return
        if name == "table" and self._table_depth:
            self._table_depth -= 1
            self._in_cell = False
            self._row_open = False
            self._parts.append("\n")
            return
        if name == "ol" and self._ol_stack:
            self._ol_continue_from = self._ol_stack.pop()
            self._ws_since_ol_end = True
            self._parts.append("\n")
            return
        if name in _BLOCK_TAGS and name != "br" and not self._in_cell:
            self._ws_since_ol_end = False
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._non_answer_depth or self._skip_depth or not data:
            return
        if self._ws_since_ol_end and data.strip():
            self._ws_since_ol_end = False
            self._ol_continue_from = 0
        if self._in_cell:
            data = data.replace("|", "｜")
        elif self._table_depth and not data.strip():
            return
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _plaintext_from_html_preserving_ol(page_html: str) -> str:
    """HTML 转正文: 有 ol 或 table 时保留序号和表格行列."""
    # 2026-09-15 - 豆包分享页 ol 序号在 CSS marker，inner_text 丢失导致门店题虚高
    # 2026-09-18 - DeepSeek 公司表是 table，inner_text 会把格子粘成一行
    if not page_html or not re.search(r"<(?:ol|table)\b", page_html, flags=re.I):
        return ""
    parser = _OlAwareHtmlToText()
    try:
        parser.feed(page_html)
        parser.close()
    except Exception:
        return ""
    text = parser.text()
    # li 内嵌套块级标签时会出现「4.\\n\\n店名」；收成「4. 店名」才能进编号榜
    text = re.sub(r"(?m)^(\d+)\.\s*\n+(?=\S)", r"\1. ", text)
    return text


def _has_markdown_ol_markers(text: str) -> bool:
    return bool(re.search(r"(?m)^\s*\d+\.\s+\S", text or ""))


def _has_markdown_table(text: str) -> bool:
    return bool(re.search(r"(?m)^\s*\|.+\|.+\|\s*$", text or ""))


def _extract_answer_from_html(page_html: str, body_text: str) -> str:
    body_clean = _strip_share_page_chrome_lines(_clean_answer_text(body_text))
    # 有表格或 <ol> 时优先走 HTML，避免 inner_text 丢掉行列和序号
    structured = _plaintext_from_html_preserving_ol(page_html or "")
    structured_clean = _strip_share_page_chrome_lines(_clean_answer_text(structured)) if structured else ""
    if structured_clean and _has_markdown_table(structured_clean) and len(structured_clean) >= 40:
        return structured_clean
    if structured_clean and _has_markdown_ol_markers(structured_clean) and len(structured_clean) >= 80:
        return structured_clean
    if len(body_clean) >= 80:
        return body_clean
    if structured_clean and len(structured_clean) >= 20:
        return structured_clean
    # fallback: strip tags from html
    plain = re.sub(r"<script[\s\S]*?</script>", " ", page_html or "", flags=re.I)
    plain = re.sub(r"<style[\s\S]*?</style>", " ", plain, flags=re.I)
    plain = re.sub(r"<[^>]+>", "\n", plain)
    plain = html.unescape(plain)
    return _strip_share_page_chrome_lines(_clean_answer_text(plain))


_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)


def _result_from_html(
    page_html: str,
    *,
    host: str,
    title: str | None = None,
    body_text: str = "",
    prompt: str | None = None,
) -> SharePageFetchResult | None:
    answer = _extract_answer_from_html(page_html, body_text)
    if _is_doubao_host(host) and not doubao_answer_ready(answer, title=title, prompt=prompt):
        ssr = extract_doubao_ssr_answer(page_html)
        if ssr and doubao_answer_ready(ssr, title=title, prompt=prompt):
            answer = ssr
    if _looks_like_share_error_page(answer) or len(answer) < 20:
        return None
    if _is_doubao_host(host) and not doubao_answer_ready(answer, title=title, prompt=prompt):
        return None
    claimed = _claimed_material_count(body_text) or _claimed_material_count(page_html)
    return SharePageFetchResult(
        answer_content=answer,
        references=_refs_from_html(page_html, host),
        title=title,
        source_host=host or None,
        claimed_refs=claimed,
    )


def _try_http_fetch(url: str, host: str, *, prompt: str | None = None) -> SharePageFetchResult | None:
    """SSR 站（豆包 thread 等）优先裸 HTTP，避免起浏览器拖垮提交。"""
    try:
        import httpx
    except ImportError:
        return None
    try:
        with httpx.Client(
            timeout=httpx.Timeout(12.0, connect=5.0),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            resp = client.get(url, headers={"User-Agent": _BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9"})
        if resp.status_code >= 400:
            return None
        page_html = resp.text or ""
        title_m = re.search(r"<title[^>]*>([^<]+)</title>", page_html, flags=re.I)
        title = html.unescape(title_m.group(1)).strip() if title_m else None
        return _result_from_html(page_html, host=host, title=title or None, prompt=prompt)
    except Exception as exc:  # noqa: BLE001
        logger.info("share page http fetch skipped host=%s err=%s", host, exc)
        return None


def _needs_browser_for_refs(host: str) -> bool:
    host_l = (host or "").lower()
    if host_l.endswith("doubao.com"):
        return False
    return any(
        host_l.endswith(h)
        for h in (
            "deepseek.com",
            "deepseek.cn",
            "qianwen.com",
            # 2026-08-14 - 生产补录多为 qianwen.my.cn，不走浏览器就抽不到材料链
            "qianwen.my.cn",
            "qianwen.v6.ai",
            "tongyi.aliyun.com",
            "yuanbao.tencent.com",
            "yb.tencent.com",
            "kimi.com",
            "moonshot.cn",
        )
    )


def _expand_citation_panels(page: Any) -> None:
    """点开千问/元宝等「参考了 N 篇 / N篇来源」面板，并点「查看全部」。"""
    selectors = (
        '[data-toolbar-type="citation"]',
        'button:has-text("引用")',
        'button:has-text("参考")',
        'span:has-text("参考了")',
        'div:has-text("参考了")',
        'span:has-text("篇材料")',
        'span:has-text("篇资料")',
        # 2026-08-14 - 千问 my.cn 分享页是「7篇来源/7条来源」，不是「参考了N篇」
        'text=/\\d+\\s*篇来源/',
        'text=/\\d+\\s*条来源/',
        '[class*="reference"]',
        'text=/参考了\\s*\\d+\\s*篇/',
        '[aria-label*="引用"]',
        '[aria-label*="参考"]',
    )
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            if not loc.is_visible():
                continue
            loc.click(timeout=1500)
            page.wait_for_timeout(1200)
        except Exception:  # noqa: BLE001
            continue
    # 2026-08-14 - 千问折叠只露 6 条，点「查看全部」才到宣称的 18 篇
    try:
        locs = page.locator("text=查看全部")
        for i in range(min(locs.count(), 4)):
            try:
                locs.nth(i).click(timeout=1500)
                page.wait_for_timeout(1000)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass


def try_fast_fetch_share_page(url: str, *, prompt: str | None = None) -> SharePageFetchResult | None:
    """HTTP/API 快路径；需 Playwright 时返回 None（由 Celery Worker 异步解析）。"""
    value = str(url or "").strip()
    if not value.startswith(("http://", "https://")):
        raise ValueError("分享链接无效")
    host = _normalize_host(value)

    qianwen_api_refs: list[dict[str, Any]] | None = None
    qianwen_api_title: str | None = None
    if _is_qianwen_share_host(host):
        api_hit = _try_qianwen_share_api(value)
        if api_hit is not None and _refs_quality_ok(api_hit.references, page_host=host):
            if len(api_hit.answer_content or "") >= 80:
                return api_hit
            qianwen_api_refs = list(api_hit.references or [])
            qianwen_api_title = api_hit.title

    http_hit = _try_http_fetch(value, host, prompt=prompt)
    if http_hit is not None and _http_refs_enough(http_hit, host):
        if qianwen_api_refs and not _refs_quality_ok(http_hit.references, page_host=host):
            http_hit.references = qianwen_api_refs
            http_hit.claimed_refs = len(qianwen_api_refs)
            if qianwen_api_title and not http_hit.title:
                http_hit.title = qianwen_api_title
        if _is_doubao_host(host) and not doubao_answer_ready(
            http_hit.answer_content, title=http_hit.title, prompt=prompt
        ):
            return None
        return http_hit
    return None


def _playwright_timeout_message(url: str) -> str:
    return "分享页打开超时，请稍后重试或更换可公开访问的链接"


def fetch_share_page_browser_combined(
    url: str,
    *,
    subtask_id: str | None = None,
    timeout_ms: int = 120000,
    prompt: str | None = None,
) -> tuple[SharePageFetchResult, str | None]:
    """一次 Playwright：解析正文/信源 + 截图（G）。

    2026-09-02 - 严格 G：即使千问 API 已命中也要开浏览器截图，禁止无截图提前返回。
    """
    from app.services.share_page_screenshot_service import capture_share_page_screenshot_from_page

    value = str(url or "").strip()
    if not value.startswith(("http://", "https://")):
        raise ValueError("分享链接无效")
    host = _normalize_host(value)

    qianwen_api_hit: SharePageFetchResult | None = None
    qianwen_api_refs: list[dict[str, Any]] | None = None
    qianwen_api_title: str | None = None
    if _is_qianwen_share_host(host):
        api_hit = _try_qianwen_share_api(value)
        if api_hit is not None and _refs_quality_ok(api_hit.references, page_host=host):
            if len(api_hit.answer_content or "") >= 80:
                # 保留 API 正文，仍进浏览器只为截图（G）
                qianwen_api_hit = api_hit
            qianwen_api_refs = list(api_hit.references or [])
            qianwen_api_title = api_hit.title

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ValueError("服务器未安装 Playwright，无法解析分享页") from exc

    mobile = host in ("yb.tencent.com", "yuanbao.tencent.com")
    shot_path: str | None = None
    try:
        _ensure_windows_playwright_event_loop()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                if mobile:
                    context = browser.new_context(
                        viewport={"width": 390, "height": 844},
                        device_scale_factor=2,
                        is_mobile=True,
                        has_touch=True,
                        user_agent=(
                            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
                            "Mobile/15E148 Safari/604.1"
                        ),
                    )
                else:
                    context = browser.new_context(
                        user_agent=_BROWSER_UA,
                        viewport={"width": 1280, "height": 900},
                    )
                page = context.new_page()
                page.goto(value, wait_until="domcontentloaded", timeout=timeout_ms)
                ssr_hit = _doubao_ssr_from_page(page, host=host, prompt=prompt)
                if qianwen_api_hit is not None or ssr_hit is not None:
                    wait_budget = 1.0
                else:
                    wait_budget = None
                body_text, title = _wait_for_share_body(
                    page, host=host, prompt=prompt, wait_budget=wait_budget
                )
                _expand_citation_panels(page)
                body_text = page.inner_text("body") or body_text
                title = (page.title() or "").strip() or title
                page_html = page.content() or ""
                result = _result_from_html(
                    page_html, host=host, title=title, body_text=body_text, prompt=prompt
                )
                if result is not None and qianwen_api_refs and not _refs_quality_ok(result.references, page_host=host):
                    result.references = qianwen_api_refs
                    result.claimed_refs = len(qianwen_api_refs)
                    if qianwen_api_title and not result.title:
                        result.title = qianwen_api_title
                if result is None and qianwen_api_refs:
                    body = _extract_answer_from_html(page_html, body_text)
                    if len(body) < 20 and qianwen_api_title:
                        body = qianwen_api_title
                    if len(body) >= 20:
                        result = SharePageFetchResult(
                            answer_content=body,
                            references=qianwen_api_refs,
                            title=title or qianwen_api_title,
                            source_host=host or None,
                            claimed_refs=len(qianwen_api_refs),
                        )
                if result is None and qianwen_api_hit is not None:
                    result = qianwen_api_hit
                if result is None and _is_doubao_host(host):
                    if ssr_hit is not None:
                        result = ssr_hit
                    else:
                        raise ValueError(share_page_unusable_message())
                if result is None:
                    answer = _extract_answer_from_html(page_html, body_text)
                    if _looks_like_share_error_page(answer):
                        raise ValueError("分享页不可用或已失效，请更换可公开访问的链接")
                    raise ValueError("未能从分享页解析到回答正文，请确认链接可公开访问")
                if _is_doubao_host(host) and not doubao_answer_ready(
                    result.answer_content, title=result.title, prompt=prompt
                ):
                    if ssr_hit is not None:
                        result = ssr_hit
                    else:
                        raise ValueError(share_page_unusable_message())
                # 浏览器正文过短时优先用 API 正文
                if (
                    qianwen_api_hit is not None
                    and len(result.answer_content or "") < 80
                    and len(qianwen_api_hit.answer_content or "") >= 80
                ):
                    result = SharePageFetchResult(
                        answer_content=qianwen_api_hit.answer_content,
                        references=result.references or qianwen_api_hit.references,
                        title=result.title or qianwen_api_hit.title,
                        source_host=result.source_host or qianwen_api_hit.source_host,
                        claimed_refs=result.claimed_refs or qianwen_api_hit.claimed_refs,
                    )
                try:
                    body_painted = (not _is_doubao_host(host)) or doubao_answer_ready(
                        body_text, title=title, prompt=prompt
                    )
                    shot_path = (
                        capture_share_page_screenshot_from_page(page, value, subtask_id=subtask_id)
                        if body_painted
                        else None
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "combined backfill screenshot failed subtask_id=%s err=%s",
                        subtask_id,
                        exc,
                    )
                    shot_path = None
                context.close()
            finally:
                browser.close()
    except PlaywrightError as exc:
        if "Timeout" in type(exc).__name__ or "timeout" in str(exc).lower():
            raise ValueError(_playwright_timeout_message(value)) from exc
        raise ValueError(f"分享页解析失败：{exc}") from exc
    return result, shot_path


def fetch_share_page(
    url: str,
    *,
    timeout_ms: int = 60000,
    prompt: str | None = None,
) -> SharePageFetchResult:
    """抓取分享页正文 + 信源；优先 HTTP，SPA/弱信源再 Playwright。"""
    value = str(url or "").strip()
    if not value.startswith(("http://", "https://")):
        raise ValueError("分享链接无效")
    host = _normalize_host(value)

    # 2026-08-14 - 千问分享信源在 share/info API，优先直调；正文过短时继续走 HTTP/浏览器补正文
    qianwen_api_refs: list[dict[str, Any]] | None = None
    qianwen_api_title: str | None = None
    if _is_qianwen_share_host(host):
        api_hit = _try_qianwen_share_api(value)
        if api_hit is not None and _refs_quality_ok(api_hit.references, page_host=host):
            if len(api_hit.answer_content or "") >= 80:
                return api_hit
            qianwen_api_refs = list(api_hit.references or [])
            qianwen_api_title = api_hit.title

    # 2026-08-07 - 补录「提交中」卡十几秒 - 截图已异步，正文仍同步 Playwright；SSR 先走 HTTP
    # 2026-08-14 - 非豆包若 HTTP 信源质量差/条数低于「参考了N篇」，继续 Playwright 点开引用面板再抽
    http_hit = _try_http_fetch(value, host, prompt=prompt)
    if http_hit is not None and _http_refs_enough(http_hit, host):
        if qianwen_api_refs and not _refs_quality_ok(http_hit.references, page_host=host):
            http_hit.references = qianwen_api_refs
            http_hit.claimed_refs = len(qianwen_api_refs)
            if qianwen_api_title and not http_hit.title:
                http_hit.title = qianwen_api_title
        if not (
            _is_doubao_host(host)
            and not doubao_answer_ready(http_hit.answer_content, title=http_hit.title, prompt=prompt)
        ):
            return http_hit

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        if http_hit is not None:
            return http_hit
        raise ValueError("服务器未安装 Playwright，无法解析分享页") from exc

    ssr_hit: SharePageFetchResult | None = None
    try:
        _ensure_windows_playwright_event_loop()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(
                    user_agent=_BROWSER_UA,
                    viewport={"width": 1280, "height": 900},
                )
                page.goto(value, wait_until="domcontentloaded", timeout=timeout_ms)
                ssr_hit = _doubao_ssr_from_page(page, host=host, prompt=prompt)
                body_text, title = _wait_for_share_body(
                    page,
                    host=host,
                    prompt=prompt,
                    wait_budget=1.0 if ssr_hit is not None else None,
                )
                _expand_citation_panels(page)
                body_text = page.inner_text("body") or body_text
                title = (page.title() or "").strip() or title
                page_html = page.content() or ""
            finally:
                browser.close()
    except PlaywrightError as exc:
        if http_hit is not None:
            if qianwen_api_refs and not _refs_quality_ok(http_hit.references, page_host=host):
                http_hit.references = qianwen_api_refs
                http_hit.claimed_refs = len(qianwen_api_refs)
            return http_hit
        if "Timeout" in type(exc).__name__ or "timeout" in str(exc).lower():
            raise ValueError(_playwright_timeout_message(value)) from exc
        raise ValueError(f"分享页解析失败：{exc}") from exc

    result = _result_from_html(
        page_html, host=host, title=title, body_text=body_text, prompt=prompt
    )
    if result is not None and qianwen_api_refs and not _refs_quality_ok(result.references, page_host=host):
        result.references = qianwen_api_refs
        result.claimed_refs = len(qianwen_api_refs)
        if qianwen_api_title and not result.title:
            result.title = qianwen_api_title
    if result is None and qianwen_api_refs:
        # 正文走浏览器失败时，至少保住 API 信源 + 标题
        body = _extract_answer_from_html(page_html, body_text)
        if len(body) < 20 and qianwen_api_title:
            body = qianwen_api_title
        if len(body) >= 20:
            result = SharePageFetchResult(
                answer_content=body,
                references=qianwen_api_refs,
                title=title or qianwen_api_title,
                source_host=host or None,
                claimed_refs=len(qianwen_api_refs),
            )
    if result is None and http_hit is not None:
        if qianwen_api_refs and not _refs_quality_ok(http_hit.references, page_host=host):
            http_hit.references = qianwen_api_refs
            http_hit.claimed_refs = len(qianwen_api_refs)
        return http_hit
    if result is None and ssr_hit is not None:
        result = ssr_hit
    if result is None:
        if _is_doubao_host(host):
            raise ValueError(share_page_unusable_message())
        answer = _extract_answer_from_html(page_html, body_text)
        if _looks_like_share_error_page(answer):
            raise ValueError("分享页不可用或已失效，请更换可公开访问的链接")
        raise ValueError("未能从分享页解析到回答正文，请确认链接可公开访问")
    if _is_doubao_host(host) and not doubao_answer_ready(
        result.answer_content, title=result.title, prompt=prompt
    ):
        if ssr_hit is not None and doubao_answer_ready(
            ssr_hit.answer_content, title=ssr_hit.title, prompt=prompt
        ):
            return ssr_hit
        raise ValueError(share_page_unusable_message())
    return result
