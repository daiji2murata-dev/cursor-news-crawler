#!/usr/bin/env python3
"""
Cursor IDE / Anysphere 関連の最新ニュース記事 URL を複数ソースから収集し、
指定件数（デフォルト 100 件）のリストを作成する。

データソース:
  - 通常: Hacker News / Google News RSS / Reddit r/cursor / dev.to
  - --ja-only: Google ニュース (hl=ja,gl=JP), Qiita, Zenn トピック, はてなタグ RSS

利用上の注意:
  - Google News の link はリダイレクトページのことがある
  - 各サイトの robots / 利用規約を遵守すること
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, urlparse, urlunparse

import feedparser
import requests

TARGET_COUNT_DEFAULT = 100
REQUEST_TIMEOUT = 30
SLEEP_SEC = 0.4

USER_AGENT = (
    "CursorNewsCrawler/1.0 (+https://cursor.com; research/educational use; "
    "respectful crawling)"
)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json, */*"})


def normalize_url(url: str) -> str:
    """重複判定用に URL を軽く正規化する。"""
    try:
        p = urlparse(url.strip())
        if not p.scheme or not p.netloc:
            return url.strip().lower()
        path = p.path.rstrip("/") or "/"
        netloc = p.netloc.lower()
        return urlunparse((p.scheme.lower(), netloc, path, "", p.query, ""))
    except Exception:
        return url.strip().lower()


def merge_unique(
    existing: list[str],
    seen: set[str],
    new_urls: Iterable[str],
    url_filter: Callable[[str], bool] | None = None,
) -> None:
    for u in new_urls:
        if not u or not u.startswith("http"):
            continue
        if url_filter is not None and not url_filter(u):
            continue
        key = normalize_url(u)
        if key in seen:
            continue
        seen.add(key)
        existing.append(u)


def fetch_hn_algolia(
    queries: list[str],
    max_pages_per_query: int = 4,
) -> list[str]:
    """Hacker News Algolia Search API から記事 URL を取得。"""
    out: list[str] = []
    for q in queries:
        for page in range(max_pages_per_query):
            try:
                r = SESSION.get(
                    "https://hn.algolia.com/api/v1/search",
                    params={
                        "query": q,
                        "tags": "story",
                        "page": page,
                        "hitsPerPage": 30,
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                r.raise_for_status()
                data: dict[str, Any] = r.json()
            except requests.RequestException as e:
                print(f"[HN] skip query={q!r} page={page}: {e}")
                continue

            hits = data.get("hits") or []
            if not hits:
                break
            for hit in hits:
                url = (hit.get("url") or "").strip()
                story = hit.get("story_url") or ""
                if url.startswith("http"):
                    out.append(url)
                elif story.startswith("http"):
                    out.append(story)
                else:
                    oid = hit.get("objectID")
                    if oid:
                        out.append(f"https://news.ycombinator.com/item?id={oid}")
            time.sleep(SLEEP_SEC)
    return out


def fetch_google_news_rss(queries: list[str], hl: str = "en", gl: str = "US") -> list[str]:
    """Google News RSS から link を取得（リダイレクト URL の場合あり）。"""
    out: list[str] = []
    ceid = f"{gl}:{hl}"
    for q in queries:
        url = (
            "https://news.google.com/rss/search?"
            + f"q={quote(q)}&hl={hl}&gl={gl}&ceid={ceid}"
        )
        try:
            r = SESSION.get(url, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"[Google RSS] skip query={q!r}: {e}")
            continue

        feed = feedparser.parse(r.content)
        for entry in feed.entries:
            link = getattr(entry, "link", None) or (entry.get("link") if isinstance(entry, dict) else None)
            if link:
                out.append(link)
        time.sleep(SLEEP_SEC)
    return out


def fetch_devto(tags: list[str], max_pages: int = 5) -> list[str]:
    """dev.to API（タグ別記事。Cursor 周辺のブログ投稿）。"""
    out: list[str] = []
    for tag in tags:
        for page in range(1, max_pages + 1):
            try:
                r = SESSION.get(
                    "https://dev.to/api/articles",
                    params={"tag": tag, "per_page": 30, "page": page},
                    timeout=REQUEST_TIMEOUT,
                )
                r.raise_for_status()
                articles = r.json()
            except (requests.RequestException, ValueError) as e:
                print(f"[dev.to] tag={tag!r} page={page}: {e}")
                break
            if not articles:
                break
            for a in articles:
                u = (a.get("url") or "").strip()
                if u.startswith("http"):
                    out.append(u)
            time.sleep(SLEEP_SEC)
    return out


def fetch_qiita(queries: list[str], per_page: int = 100) -> list[str]:
    """Qiita 公開 API（日本語記事が中心）。"""
    out: list[str] = []
    cap = min(per_page, 100)
    for q in queries:
        try:
            r = SESSION.get(
                "https://qiita.com/api/v2/items",
                params={"query": q, "per_page": cap},
                timeout=REQUEST_TIMEOUT,
            )
            r.raise_for_status()
            items = r.json()
        except (requests.RequestException, ValueError, TypeError) as e:
            print(f"[Qiita] query={q!r}: {e}")
            continue
        if not isinstance(items, list):
            continue
        for it in items:
            u = (it.get("url") or "").strip() if isinstance(it, dict) else ""
            if u.startswith("http"):
                out.append(u)
        time.sleep(SLEEP_SEC)
    return out


def fetch_hatena_tag_rss(tags: list[str]) -> list[str]:
    """はてなブックマークのタグ RSS（日本語コミュニティ）。"""
    out: list[str] = []
    for tag in tags:
        url = f"https://b.hatena.ne.jp/t/{quote(tag)}/rss"
        try:
            r = SESSION.get(url, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"[Hatena] tag={tag!r}: {e}")
            continue
        feed = feedparser.parse(r.content)
        for entry in feed.entries:
            link = getattr(entry, "link", None) or (
                entry.get("link") if isinstance(entry, dict) else None
            )
            if link:
                out.append(link)
        time.sleep(SLEEP_SEC)
    return out


def fetch_zenn_topic_articles(topic_names: list[str], max_pages: int = 15) -> list[str]:
    """Zenn トピック別記事 API（topic_name クエリ）。"""
    out: list[str] = []
    for name in topic_names:
        for page in range(1, max_pages + 1):
            try:
                r = SESSION.get(
                    "https://zenn.dev/api/articles",
                    params={"topic_name": name, "page": page},
                    timeout=REQUEST_TIMEOUT,
                )
                r.raise_for_status()
                data = r.json()
            except (requests.RequestException, ValueError, TypeError) as e:
                print(f"[Zenn] topic={name!r} page={page}: {e}")
                break
            articles = data.get("articles") if isinstance(data, dict) else None
            if not articles:
                break
            for a in articles:
                if isinstance(a, dict):
                    p = a.get("path") or ""
                    if isinstance(p, str) and p.startswith("/"):
                        out.append(f"https://zenn.dev{p}")
            time.sleep(SLEEP_SEC)
    return out


def fetch_reddit_subcursor(limit_per_call: int = 100, max_calls: int = 3) -> list[str]:
    """r/cursor の新着投稿 URL（Reddit または外部リンク）。"""
    out: list[str] = []
    after: str | None = None
    for _ in range(max_calls):
        params: dict[str, str | int] = {"limit": limit_per_call}
        if after:
            params["after"] = after
        try:
            r = SESSION.get(
                "https://www.reddit.com/r/cursor/new.json",
                params=params,
                timeout=REQUEST_TIMEOUT,
                headers={**SESSION.headers, "Accept": "application/json"},
            )
            r.raise_for_status()
            data = r.json()
        except requests.RequestException as e:
            print(f"[Reddit] {e}")
            break

        children = data.get("data", {}).get("children", [])
        if not children:
            break
        for c in children:
            p = (c.get("data") or {})
            u = (p.get("url") or "").strip()
            permalink = p.get("permalink")
            if u.startswith("http"):
                out.append(u)
            elif permalink:
                out.append(f"https://www.reddit.com{permalink}")
        after = data.get("data", {}).get("after")
        if not after:
            break
        time.sleep(SLEEP_SEC * 2)
    return out


# Cursor / エディタ文脈でノイズになりやすいドメインを軽く除外（必要ならコメントアウト）
NOISE_HOST_SUBSTRINGS = (
    "dictionary.",
    "cursor.com/css",  # 誤マッチ用（通常は出ない）
)

# 日本語メディア・コミュニティでホストが .jp でないもの
JA_ORIENTED_NETLOCS = frozenset(
    {
        "qiita.com",
        "www.qiita.com",
        "zenn.dev",
        "www.zenn.dev",
        "note.com",
        "www.note.com",
        "note.mu",
        "www.note.mu",
    }
)


def _netloc_host(url: str) -> str:
    try:
        h = urlparse(url).netloc.lower()
        if "@" in h:
            h = h.rsplit("@", 1)[-1]
        return h.split(":")[0]
    except Exception:
        return ""


def is_japanese_site(url: str) -> bool:
    """
    日本向けサイトとみなす URL か（ホストベースのヒューリスティック）。
    Google ニュースの集約リンクは hl=ja&gl=JP の取得結果として許容する。
    """
    h = _netloc_host(url)
    if not h:
        return False
    if h == "news.google.com":
        return True
    if h.endswith(".jp"):
        return True
    if h in JA_ORIENTED_NETLOCS:
        return True
    if ".hatenablog.jp" in h or h.endswith(".hatenablog.jp"):
        return True
    try:
        path = urlparse(url).path
        if re.match(r"^/ja(?:/|$)", path):
            return True
    except Exception:
        pass
    return False


def is_probably_cursor_related(url: str) -> bool:
    u = url.lower()
    if any(b in u for b in NOISE_HOST_SUBSTRINGS):
        return False
    if _netloc_host(url) == "news.google.com":
        return True
    keywords = (
        "cursor",
        "anysphere",
        "vscode",
        "copilot",
        "agent",
        "ide",
        "ai code",
        "コード生成",
        "llm",
        "claude",
        "programming",
        "developer",
    )
    return any(k in u for k in keywords)


def run(target: int, strict_filter: bool, ja_only: bool) -> list[str]:
    seen: set[str] = set()
    collected: list[str] = []
    site_filter: Callable[[str], bool] | None = is_japanese_site if ja_only else None

    hn_queries = [
        "Cursor IDE",
        "Cursor editor AI",
        "Anysphere Cursor",
        "Cursor AI coding",
        "Cursor code editor",
        "Cursor Composer",
        "VS Code fork Cursor",
        "Cursor IDE review",
    ]
    g_queries = [
        "Cursor IDE AI",
        "Cursor editor Anysphere",
        "Cursor AI programming",
        "カーソル エディタ AI",
        "Cursor アプリ 開発",
    ]
    g_queries_ja = [
        "Cursor エディタ AI",
        "Cursor IDE 日本語",
        "Anysphere Cursor",
        "カーソル エディタ",
        "Cursor AI コーディング",
        "Cursor VS Code",
        "Cursor 料金",
        "Cursor 使い方",
    ]
    devto_tags = ["cursor", "cursorai", "anysphere", "aieditor", "vscode"]
    qiita_queries = [
        "Cursor",
        "Cursor IDE",
        "Anysphere",
        "Cursor AI",
        "cursor editor",
    ]
    zenn_topics = ["cursor", "vscode", "ai", "githubcopilot"]
    hatena_tags = ["Cursor", "cursor", "cursorIDE", "Anysphere"]

    if ja_only:
        # 日本語ドメイン（Qiita / Zenn / はてな）を先に埋め、Google は不足分で補完
        merge_unique(collected, seen, fetch_qiita(qiita_queries), site_filter)
        if len(collected) < target:
            merge_unique(collected, seen, fetch_zenn_topic_articles(zenn_topics), site_filter)
        if len(collected) < target:
            merge_unique(collected, seen, fetch_hatena_tag_rss(hatena_tags), site_filter)
        if len(collected) < target:
            merge_unique(
                collected, seen, fetch_google_news_rss(g_queries_ja, hl="ja", gl="JP"), site_filter
            )
        if len(collected) < target:
            merge_unique(collected, seen, fetch_google_news_rss(g_queries, hl="ja", gl="JP"), site_filter)
        if len(collected) < target:
            merge_unique(
                collected,
                seen,
                fetch_google_news_rss([*g_queries, *g_queries_ja], hl="ja", gl="JP"),
                site_filter,
            )
    else:
        merge_unique(collected, seen, fetch_hn_algolia(hn_queries, max_pages_per_query=5))
        if len(collected) < target:
            merge_unique(collected, seen, fetch_google_news_rss(g_queries))
        if len(collected) < target:
            merge_unique(collected, seen, fetch_google_news_rss(g_queries, hl="ja", gl="JP"))
        if len(collected) < target:
            merge_unique(collected, seen, fetch_reddit_subcursor())
        if len(collected) < target:
            merge_unique(collected, seen, fetch_devto(devto_tags))

    if strict_filter:
        filtered = [u for u in collected if is_probably_cursor_related(u)]
        if len(filtered) < min(target, len(collected) // 2):
            # フィルタが厳しすぎる場合はフィルタ前を優先
            result = collected[:target]
        else:
            # フィルタ後で不足なら未使用分を足す
            rest = [u for u in collected if u not in filtered]
            result = filtered[:target]
            for u in rest:
                if len(result) >= target:
                    break
                if u not in result:
                    result.append(u)
            result = result[:target]
    else:
        result = collected[:target]

    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect Cursor-related news URLs.")
    parser.add_argument(
        "-n",
        "--num",
        type=int,
        default=TARGET_COUNT_DEFAULT,
        help=f"Target URL count (default: {TARGET_COUNT_DEFAULT})",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="cursor_news_urls.json",
        help="Output JSON path",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Prefer URLs that look Cursor/AI-dev related (may fall back if too few)",
    )
    parser.add_argument(
        "--ja-only",
        action="store_true",
        help="日本向けホスト・主要日本語サービスの URL のみ（Google ニュース JP 含む）",
    )
    args = parser.parse_args()

    urls = run(args.num, strict_filter=args.strict, ja_only=args.ja_only)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "target_count": args.num,
        "actual_count": len(urls),
        "ja_only": args.ja_only,
        "urls": urls,
    }
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    txt_path = re.sub(r"\.json$", ".txt", args.output)
    if txt_path == args.output:
        txt_path = args.output + ".txt"
    with open(txt_path, "w", encoding="utf-8") as f:
        for u in urls:
            f.write(u + "\n")

    print(f"Wrote {len(urls)} URLs to {args.output} and {txt_path}")
    if len(urls) < args.num:
        print(
            f"Note: only {len(urls)} unique URLs collected "
            f"(increase queries or re-run later for fresher pools)."
        )


if __name__ == "__main__":
    main()
